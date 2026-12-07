use money_core::{Cents, Day};

use crate::dec::Dec;
use crate::difflib::Matcher;
use crate::py::{self, Err, group, rx};

const D: &str = "0-9OoDQIl|i!SsBZzGbgq";

pub const TENDER_WORDS: [&str; 10] = [
    "DEBIT",
    "VISA",
    "CASH",
    "GIFT CARD",
    "MCARD",
    "MASTERCARD",
    "AMEX",
    "DISCOVER",
    "EBT",
    "CREDIT",
];

rx!(UPC0, r"(?<![0-9])([0-9]{12})(?![0-9])");
rx!(UPC1, format!(r"(?<![0-9A-Z])([{D}]{{11,13}})(?![0-9])"));
rx!(UPC2, r"(?<![0-9])([0-9][0-9 ]{11,14}[0-9])(?![0-9])");
rx!(UPC_LONG, r"(?<![0-9])([0-9]{13,15})(?![0-9])");
rx!(
    PRICE,
    format!(r"(?<![0-9.,])([{D}]{{1,4}})\s?[.,·:]\s?([{D}]{{2}})(?![0-9])")
);
rx!(
    PRICE_LOOSE,
    format!(r"(?<![0-9.,])([{D}]{{1,4}})\s?[.,·:]\s?([{D}]{{2}})[0-9](?![0-9])")
);
rx!(PRICE_NODOT, r"(?<![0-9.,])([0-9]{3,6})(?![0-9.,])");
rx!(
    GROUPED_PRICE,
    format!(r"(?<![0-9.,])([{D}]{{1,7}})\s?[.,·:]\s?([{D}]{{2}})(?![0-9])")
);
rx!(
    GROUPED_LOOSE,
    format!(r"(?<![0-9.,])([{D}]{{1,7}})\s?[.,·:]\s?([{D}]{{2}})[0-9](?![0-9])")
);
rx!(
    COMMA_PRICE,
    format!(r"(?<![0-9.,])[{D}]{{1,4}}\s?,\s?[{D}]{{2}}(?![0-9.,])")
);
rx!(COMMA_TRAILING, at_start, format!(r"^[{D}.,:]"));
rx!(SPACE_GROUP_PREFIX, r"(?<![0-9])\d{1,3}\s+$");
rx!(SPACE_GROUP_COMMA, at_start, r"^\S{3},");
rx!(DOT_AMOUNT, r"(?<![0-9.,])[0-9]{1,7}\.[0-9]{2}(?![0-9.,])");
rx!(GROUP_SEPARATOR, r"(?<=\d),(?=\d)");
rx!(GROUP_REMOVE, r",(?=\d{3}(?!\d))");
rx!(RATE, format!(r"([{D}]{{1,2}}\s?[.,]\s?[{D}]{{2,5}})\s*%?"));
rx!(
    WEIGHT,
    format!(
        r"([{D}]{{1,2}}[.,][{D}]{{2,3}})\s*[L1I|]?[B8]S?\s*[@&]\s*\$?([{D}]{{1,3}}[.,][{D}]{{2}})"
    )
);
rx!(
    QTY,
    at_start,
    format!(r"^\s*([1-9])\s*[@&]\s*\$?([{D}]{{1,4}}[.,][{D}]{{2}})(?:\s*EA)?\s*$")
);
rx!(RATE_FULL, at_start, r"^(\d{1,2})\.(\d{2,5})$");
rx!(
    DT,
    r"([0-9]{2})/([0-9]{2})/([0-9]{2}(?:[0-9]{2})?)\s*([0-9]{1,2})[:.]([0-9]{2})(?:[:.][0-9]{2})?\s*([AP]M)?"
);
rx!(TAX_N, format!(r"TAX\s*([{D}])\s+(?=[{D}]{{1,2}}\s?[.,])"));
rx!(TAX_ON, r"\bON\s*\$?\s*([0-9OIlSB]{1,5}[.,][0-9OIlSB]{2})");
rx!(IS_TAX, r"\bTAX\b|TAX\s*[0-9]");
rx!(
    TAX_SHAPE,
    r"[0-9OIl]\s?[.,]\s?[0-9OIl]{2,5}\s*%|%|\bON\b|TAX\s*[0-9]"
);
rx!(COUNT0, r"ITEMS?\s*S[O0]LD\s*=?\s*([0-9OIl]{1,3})");
rx!(COUNT1, r"ITEM\s*C[O0]UNT\s*:?\s*([0-9OIl]{1,3})");
rx!(COUNT2, r"ITEMS\s*PURCHASED\s*:?\s*([0-9OIl]{1,3})");
rx!(TOTAL_WORD, r"T[O0]TAL");
rx!(
    DATE_ISO,
    r"(?<![0-9])([0-9]{4})-([0-9]{2})-([0-9]{2})(?![0-9])"
);
rx!(
    DATE_NUM,
    r"(?<![0-9])([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{2}(?:[0-9]{2})?)(?![0-9])"
);
rx!(
    DATE_WORD,
    r"\b([A-Z]{3,9})\.?\s+([0-9]{1,2}),?\s+([0-9]{4})(?![0-9])"
);
rx!(
    TOTAL_LABEL,
    at_start,
    r"^(?:T[O0]TAL|(?:AMOUNT|BALANCE)\s+(?:DUE|PAID|OWED))\s*:?\s*\$?\s*[0-9]"
);

rx!(THREE, r"[A-Z]{3}");
rx!(LEAD_JUNK, at_start, r"^[^A-Z0-9]+");
rx!(
    HEADER_WORDS,
    r"\b(TEL|PHONE|DATE|TIME|TRANS|STORE|REG|MANAGER)\b"
);
rx!(WM_ST, r"ST\s*#?\s*([0-9OIl]{4})");
rx!(WM_TC, r"TC\s*#\s*([0-9OIl ]{20,30})");
rx!(F_FLAG, at_start, r"^\s*F\b");
rx!(TG_STORE, r"STORE\s*T?-?\s*([0-9OIl]{4})");
rx!(TG_REC, r"REC\s*#\s*([0-9OIl\- ]{20,40})");
rx!(TG_CODE, at_start, format!(r"^([{D}]{{9}})\s+(.*)$"));
rx!(TG_FLAG, r"\s([A-Z]{1,2})\s*\$?$");
rx!(TG_DEPT, full, r"[A-Z &]{3,}");
rx!(CO_WHSE, r"WHSE\s*:?\s*([0-9OIl]{3,4})");
rx!(
    CO_TRN,
    r"TRM\s*:?\s*([0-9OIl]{1,3})\s*TRN\s*:?\s*([0-9OIl]{1,6})"
);
rx!(CO_SAVE, r"/\s*[0-9OIl]{4,7}");
rx!(
    CO_ITEM,
    at_start,
    format!(r"^(?:E\s+)?([{D}]{{4,7}})\s+(.*)$")
);
rx!(PB_STORE, r"STORE\s*#?\s*([0-9OIl]{4})");
rx!(PB_TRANS, r"TRANS\s*#\s*([0-9OIl]{3,8})");
rx!(PB_RULE, r"-{8,}|={8,}");
rx!(PB_STORE_LINE, full, r"STORE\s*#?\s*[0-9OIl]{4}");
rx!(RULER, full, r"[-=_ .]+");
rx!(GN_TRANS, r"TRANS\s*#?\s*([0-9OIl]{4,8})");
rx!(
    GN_DATE,
    r"DATE\s*([0-9]{2})/([0-9]{2})/([0-9]{2,4})\s*TIME\s*([0-9]{1,2})[:.]([0-9]{2})"
);
rx!(GN_RULE, r"-{8,}|={8,}|_{8,}");

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Item {
    pub desc: String,
    pub raw: String,
    pub upc: Option<String>,
    pub upc_alt: Option<String>,
    pub code: Option<String>,
    pub price: Option<Cents>,
    pub flag: Option<String>,
    pub fs: bool,
    pub disc: Cents,
    pub weight: Option<(Dec, Option<Cents>)>,
    pub qty: Option<(i64, Option<Cents>)>,
    pub upc_votes: i64,
    pub flag_votes: i64,
    pub flag_seen: i64,
}

pub type Tax = (Option<String>, Option<Cents>, Option<Cents>);

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Ordered<V>(pub Vec<(String, V)>);

impl<V: Clone> Ordered<V> {
    pub fn get(&self, k: &str) -> Option<&V> {
        self.0.iter().find(|(x, _)| x == k).map(|(_, v)| v)
    }
    pub fn has(&self, k: &str) -> bool {
        self.get(k).is_some()
    }
    pub fn set(&mut self, k: &str, v: V) {
        match self.0.iter_mut().find(|(x, _)| x == k) {
            Some(slot) => slot.1 = v,
            None => self.0.push((k.to_string(), v)),
        }
    }
    pub fn setdefault(&mut self, k: &str, v: V) {
        if !self.has(k) {
            self.0.push((k.to_string(), v));
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Reading {
    pub engine: String,
    pub template: String,
    pub items: Vec<Item>,
    pub subtotal: Option<Cents>,
    pub taxes: Vec<(i64, Tax)>,
    pub total: Option<Cents>,
    pub tenders: Vec<(String, Cents)>,
    pub change: Option<Cents>,
    pub cash_back: Option<Cents>,
    pub sold: Option<i64>,
    pub ident: Ordered<String>,
    pub lines: Vec<String>,
    pub grammar: String,
    pub rdisc: Cents,
    pub notes_cents: Cents,
    pub summary: Ordered<Cents>,
    pub types: Option<Vec<String>>,
    pub pack_version: Option<i64>,
}

impl Reading {
    pub fn new(engine: &str, template: &str, lines: &[String]) -> Reading {
        Reading {
            engine: engine.into(),
            template: template.into(),
            items: vec![],
            subtotal: None,
            taxes: vec![],
            total: None,
            tenders: vec![],
            change: None,
            cash_back: None,
            sold: None,
            ident: Ordered::default(),
            lines: lines.to_vec(),
            grammar: "v1".into(),
            rdisc: Cents(0),
            notes_cents: Cents(0),
            summary: Ordered::default(),
            types: None,
            pack_version: None,
        }
    }

    pub fn set_tax(&mut self, n: i64, t: Tax) {
        match self.taxes.iter_mut().find(|(k, _)| *k == n) {
            Some(slot) => slot.1 = t,
            None => self.taxes.push((n, t)),
        }
    }

    pub fn tax(&self, n: i64) -> Option<&Tax> {
        self.taxes.iter().find(|(k, _)| *k == n).map(|(_, t)| t)
    }

    fn last_item(&mut self) -> &mut Item {
        self.items.last_mut().unwrap()
    }
}

pub fn norm(line: &str) -> String {
    let s = py::upper(&py::nfkc(line))
        .replace('，', ",")
        .replace('。', ".");
    py::ascii_squash(&s)
}

pub fn normalize_desc(desc: &str) -> String {
    let s: String = norm(desc)
        .chars()
        .map(|c| {
            if c.is_ascii_uppercase() || c.is_ascii_digit() || c == '&' || c == '%' {
                c
            } else {
                ' '
            }
        })
        .collect();
    s.split(' ')
        .filter(|w| !w.is_empty())
        .collect::<Vec<_>>()
        .join(" ")
}

fn conf(c: char) -> char {
    match c {
        'O' | 'o' | 'D' | 'Q' => '0',
        'I' | 'l' | '|' | 'i' | '!' => '1',
        'S' | 's' => '5',
        'B' => '8',
        'Z' | 'z' => '2',
        'G' | 'b' => '6',
        'g' | 'q' => '9',
        _ => c,
    }
}

pub fn digits(tok: &str) -> String {
    tok.chars().filter(|&c| c != ' ').map(conf).collect()
}

pub fn to_cents(whole: &str, frac: &str) -> Result<Option<Cents>, Err> {
    let (w, f) = (digits(whole), digits(frac));
    if !(py::str_isdigit(&w) && py::str_isdigit(&f)) {
        return Ok(None);
    }
    Ok(Some(Cents(py::int_digits(&w)? * 100 + py::int_digits(&f)?)))
}

fn ascii_int(s: &str) -> i64 {
    s.parse().unwrap()
}

pub fn last_price(s: &str, allow_nodot: bool) -> Result<(Option<Cents>, isize, isize), Err> {
    price_with_comma(s, allow_nodot, true)
}

fn thousands(s: &str, allow_comma: bool) -> Option<(String, bool)> {
    let separators = GROUP_SEPARATOR.all(s);
    for m in &separators {
        let at = m.get(0).unwrap().start();
        let tail: Vec<char> = s[at + 1..].chars().take(4).collect();
        if tail.len() < 3
            || !tail[..3].iter().copied().all(py::isdigit)
            || tail.get(3).is_some_and(|&c| py::isdigit(c))
        {
            let decimal = COMMA_PRICE.all(s).into_iter().find(|d| {
                let d = d.get(0).unwrap();
                d.start() <= at && at < d.end()
            });
            let valid_decimal = decimal.is_some_and(|d| {
                let d = d.get(0).unwrap();
                !COMMA_TRAILING.hit(&s[d.end()..])
                    && !(SPACE_GROUP_PREFIX.hit(&s[..d.start()])
                        && SPACE_GROUP_COMMA.hit(&s[d.start()..]))
            });
            return (separators.len() == 1 && allow_comma && valid_decimal)
                .then(|| (s.into(), false));
        }
    }
    if !separators.is_empty() {
        let mut normalized = s.to_string();
        for m in GROUP_REMOVE.all(s).iter().rev() {
            let m = m.get(0).unwrap();
            normalized.replace_range(m.start()..m.end(), "");
        }
        return Some((normalized, true));
    }
    if !allow_comma && COMMA_PRICE.hit(s) {
        return None;
    }
    Some((s.into(), false))
}

fn price_with_comma(
    s: &str,
    allow_nodot: bool,
    allow_comma: bool,
) -> Result<(Option<Cents>, isize, isize), Err> {
    let Some((normalized, grouped)) = thousands(s, allow_comma) else {
        return Ok((None, -1, -1));
    };
    let original = s;
    let s = normalized.as_str();
    let (price, loose) = if grouped {
        (&*GROUPED_PRICE, &*GROUPED_LOOSE)
    } else {
        (&*PRICE, &*PRICE_LOOSE)
    };
    let removed: Vec<_> = if grouped {
        GROUP_REMOVE
            .all(original)
            .iter()
            .enumerate()
            .map(|(i, m)| m.get(0).unwrap().start() - i)
            .collect()
    } else {
        vec![]
    };
    let in_scope = |m: &fancy_regex::Captures<'_>| {
        let whole = m.get(1).unwrap();
        if !grouped || whole.as_str().chars().count() <= 4 {
            return true;
        }
        let (mut start, mut end) = (whole.start(), whole.end());
        start += removed.partition_point(|&at| at <= start);
        end += removed.partition_point(|&at| at < end);
        original[start..end].contains(',')
    };
    let mut ms: Vec<_> = price.all(s).into_iter().filter(&in_scope).collect();
    if ms.is_empty() {
        ms = loose.all(s).into_iter().filter(in_scope).collect();
    }
    if let Some(m) = ms.last() {
        let whole = m.get(0).unwrap();
        return Ok((
            to_cents(group(m, 1), group(m, 2))?,
            (whole.start() + removed.partition_point(|&at| at <= whole.start())) as isize,
            (whole.end() + removed.partition_point(|&at| at < whole.end())) as isize,
        ));
    }
    if allow_nodot
        && !grouped
        && let Some(m) = PRICE_NODOT.all(s).last()
    {
        let v = group(m, 1);
        let whole = m.get(0).unwrap();
        let cents = ascii_int(&v[..v.len() - 2]) * 100 + ascii_int(&v[v.len() - 2..]);
        return Ok((
            Some(Cents(cents)),
            (whole.start() + removed.partition_point(|&at| at <= whole.start())) as isize,
            (whole.end() + removed.partition_point(|&at| at < whole.end())) as isize,
        ));
    }
    Ok((None, -1, -1))
}

pub fn lp(s: &str, allow_nodot: bool) -> (Option<Cents>, isize, isize) {
    last_price(s, allow_nodot).expect("ASCII price")
}

fn confusable(s: &str) -> Vec<char> {
    s.chars()
        .filter(|&c| c != ' ')
        .map(|c| match c {
            '0' => 'O',
            '1' => 'I',
            '5' => 'S',
            '8' => 'B',
            _ => c,
        })
        .collect()
}

pub fn fuzzy_has(s: &str, word: &str, cutoff: f64) -> bool {
    let t = confusable(s);
    let w = confusable(word);
    let n = w.len();
    if n == 0 || t.windows(n).any(|x| x == w.as_slice()) {
        return true;
    }
    let m = Matcher::new(&w);
    let stop = if t.len() >= n { t.len() - n + 1 } else { 1 };
    (0..stop).any(|i| m.ratio(&t[i.min(t.len())..(i + n).min(t.len())]) >= cutoff)
}

pub fn upc_ok(u: Option<&str>) -> Result<bool, Err> {
    let Some(u) = u else { return Ok(false) };
    if u.is_empty() || py::char_len(u) != 12 || !py::str_isdigit(u) {
        return Ok(false);
    }
    let d: Vec<u32> = u
        .chars()
        .map(|c| py::decimal(c).ok_or(Err::ValueError))
        .collect::<Result<_, _>>()?;
    let odd: u32 = d[0..11].iter().step_by(2).sum();
    let even: u32 = d[1..11].iter().step_by(2).sum();
    Ok((odd * 3 + even + d[11]).is_multiple_of(10))
}

pub fn upc_fine(u: Option<&str>) -> bool {
    upc_ok(u).unwrap_or(false)
}

fn upc_alts(c: char) -> Option<&'static str> {
    match c {
        'B' => Some("83"),
        'G' => Some("60"),
        'Z' => Some("27"),
        'S' => Some("58"),
        _ => None,
    }
}

pub fn resolve_upc(token: &str) -> Option<String> {
    let tok: Vec<char> = token.chars().filter(|&c| c != ' ').collect();
    let plain: Vec<char> = tok.iter().map(|&c| conf(c)).collect();
    if plain.len() != 12 {
        return None;
    }
    let amb: Vec<usize> = (0..tok.len())
        .filter(|&i| upc_alts(tok[i]).is_some())
        .collect();
    let as_str = |v: &[char]| v.iter().collect::<String>();
    if amb.is_empty() {
        let p = as_str(&plain);
        return upc_fine(Some(&p)).then_some(p);
    }
    if amb.len() > 3 {
        return None;
    }
    let mut passing: Vec<String> = vec![];
    let choices: Vec<Vec<char>> = amb
        .iter()
        .map(|&i| upc_alts(tok[i]).unwrap().chars().collect())
        .collect();
    let total: usize = choices.iter().map(|c| c.len()).product();
    for mut k in 0..total {
        let mut cand = plain.clone();
        for (slot, opts) in amb.iter().zip(&choices).rev() {
            cand[*slot] = opts[k % opts.len()];
            k /= opts.len();
        }
        let c = as_str(&cand);
        if upc_fine(Some(&c)) && !passing.contains(&c) {
            passing.push(c);
        }
    }
    if passing.len() == 1 {
        passing.pop()
    } else {
        None
    }
}

fn find_upc(s: &str) -> Option<(String, usize, usize)> {
    let span = |m: &fancy_regex::Captures| {
        let w = m.get(0).unwrap();
        (group(m, 1).to_string(), w.start(), w.end())
    };
    if let Some(m) = UPC0.caps(s) {
        return Some(span(&m));
    }
    if let Some(m) = UPC_LONG.caps(s) {
        return Some(span(&m));
    }
    for rx in [&*UPC1, &*UPC2] {
        for m in rx.all(s) {
            let g = group(&m, 1);
            let d = digits(g);
            if g.chars().filter(|c| c.is_ascii_digit()).count() >= 8
                && matches!(d.chars().count(), 11..=13)
            {
                return Some(span(&m));
            }
        }
    }
    None
}

pub fn parse_rate(s: &str, decimals: usize) -> Result<Option<String>, Err> {
    let d = digits(&s.replace(',', ".").replace([' ', '%'], ""));
    if let Some(m) = RATE_FULL.caps(&d) {
        return Ok(Some(format!(
            "{}.{}",
            py::int_digits(group(&m, 1))?,
            group(&m, 2)
        )));
    }
    let n = py::char_len(&d);
    if py::str_isdigit(&d) && decimals < n && n <= decimals + 2 {
        let cut = d.char_indices().nth(n - decimals).unwrap().0;
        return Ok(Some(format!(
            "{}.{}",
            py::int_digits(&d[..cut])?,
            &d[cut..]
        )));
    }
    Ok(None)
}

fn year(y: i64) -> i64 {
    if y < 100 { y + 2000 } else { y }
}

pub fn dt(mo: &str, d: &str, y: &str, hh: &str, mm: &str, ampm: Option<&str>) -> Option<String> {
    let (mo, d, y, mut h, m) = (
        ascii_int(mo),
        ascii_int(d),
        year(ascii_int(y)),
        ascii_int(hh),
        ascii_int(mm),
    );
    if let Some(ap) = ampm.filter(|a| !a.is_empty()) {
        h = h % 12 + if ap.starts_with('P') { 12 } else { 0 };
    }
    if !((1..=12).contains(&mo)
        && (1..=31).contains(&d)
        && (0..=23).contains(&h)
        && (0..=59).contains(&m)
        && (2000..=2099).contains(&y))
    {
        return None;
    }
    Day::from_ymd(y as i32, mo as u32, d as u32).ok()?;
    Some(format!("{y:04}-{mo:02}-{d:02}T{h:02}:{m:02}"))
}

pub fn parse_dt(r: &mut Reading, s: &str) {
    if r.ident.has("dt") {
        return;
    }
    if let Some(m) = DT.caps(s) {
        if let Some(v) = dt(
            group(&m, 1),
            group(&m, 2),
            group(&m, 3),
            group(&m, 4),
            group(&m, 5),
            m.get(6).map(|x| x.as_str()),
        ) {
            r.ident.set("dt", v);
            return;
        }
    }
    let stamp = if let Some(m) = DATE_ISO.caps(s) {
        dt(group(&m, 2), group(&m, 3), group(&m, 1), "0", "0", None)
    } else if let Some(m) = DATE_WORD.caps(s) {
        [
            ("JAN", "JANUARY"),
            ("FEB", "FEBRUARY"),
            ("MAR", "MARCH"),
            ("APR", "APRIL"),
            ("MAY", "MAY"),
            ("JUN", "JUNE"),
            ("JUL", "JULY"),
            ("AUG", "AUGUST"),
            ("SEP", "SEPTEMBER"),
            ("OCT", "OCTOBER"),
            ("NOV", "NOVEMBER"),
            ("DEC", "DECEMBER"),
        ]
        .iter()
        .position(|(short, full)| group(&m, 1) == *short || group(&m, 1) == *full)
        .and_then(|month| {
            dt(
                &(month + 1).to_string(),
                group(&m, 2),
                group(&m, 3),
                "0",
                "0",
                None,
            )
        })
    } else if let Some(m) = DATE_NUM.caps(s) {
        let (month, day) = if group(&m, 2) == "." {
            (group(&m, 3), group(&m, 1))
        } else {
            (group(&m, 1), group(&m, 3))
        };
        dt(month, day, group(&m, 4), "0", "0", None)
    } else {
        None
    };
    if let Some(stamp) = stamp {
        r.ident.set("dt", stamp);
    }
}

pub fn detect_template(lines: &[String]) -> &'static str {
    let head = lines
        .iter()
        .take(7)
        .map(|l| norm(l))
        .collect::<Vec<_>>()
        .join(" ");
    if fuzzy_has(&head, "WALMART", 0.9) || fuzzy_has(&head, "SAVE MONEY", 0.75) {
        "walmart"
    } else if fuzzy_has(&head, "TARGET", 0.84) || fuzzy_has(&head, "EXPECT MORE", 0.8) {
        "target"
    } else if fuzzy_has(&head, "COSTCO", 0.8) || fuzzy_has(&head, "WHOLESALE", 0.8) {
        "costco"
    } else if fuzzy_has(&head, "SAMPLEMART", 0.8) {
        "samplemart"
    } else {
        "generic"
    }
}

fn cut(s: &str, a: usize, b: usize) -> String {
    format!("{} {}", &s[..a], &s[b..])
}

fn tax_line(r: &mut Reading, s: &str, decimals: usize) {
    let mut n = None;
    let m = TAX_N.caps(s);
    let mut rest = s.to_string();
    if let Some(m) = &m {
        let g = digits(group(m, 1));
        if py::str_isdigit(&g) && r.template == "walmart" {
            n = Some(ascii_int(&g));
        }
        rest = s[m.get(0).unwrap().end()..].to_string();
    }
    let mut base = None;
    if let Some(mb) = TAX_ON.caps(&rest) {
        base = lp(group(&mb, 1), false).0;
        let w = mb.get(0).unwrap();
        rest = cut(&rest, w.start(), w.end());
    }
    let mut rate = None;
    for mr in RATE.all(&rest) {
        let w = mr.get(0).unwrap();
        let tail = &rest[w.end() - 1..(w.end() + 2).min(rest.len())];
        let token = group(&mr, 1);
        let compact = token.replace(' ', "");
        let frac = compact.rsplit(['.', ',']).next().unwrap();
        let pct_after = rest.find('%').is_some_and(|i| i + 1 >= w.end());
        if tail.contains('%') || frac.len() >= 3 || pct_after {
            rate = parse_rate(token, decimals).unwrap();
            if rate.is_some() {
                rest = cut(&rest, w.start(), w.end());
                break;
            }
        }
    }
    let amount = lp(&rest, true).0;
    let n = n.unwrap_or(r.taxes.len() as i64 + 1);
    r.set_tax(n, (rate, amount, base));
}

fn is_tax_line(s: &str) -> bool {
    IS_TAX.hit(s) && !fuzzy_has(s, "TOTAL", 0.9)
}

fn is_subtotal(s: &str) -> bool {
    fuzzy_has(s, "SUBTOTAL", 0.8) || fuzzy_has(s, "SUB TOTAL", 0.8)
}

pub fn parse_totals_line(r: &mut Reading, s: &str) -> bool {
    if is_subtotal(s) || (r.template == "samplemart" && s.contains("ORDER TOTAL")) {
        r.subtotal = lp(s, true).0;
        return true;
    }
    for rx in [&*COUNT0, &*COUNT1, &*COUNT2] {
        if let Some(m) = rx.caps(s) {
            let v = digits(group(&m, 1));
            r.sold = py::str_isdigit(&v).then(|| ascii_int(&v));
            return true;
        }
    }
    if is_tax_line(s) && (TAX_SHAPE.hit(s) || r.template == "generic") {
        let decimals = match r.template.as_str() {
            "walmart" | "costco" => 3,
            "target" => 5,
            _ => 2,
        };
        tax_line(r, s, decimals);
        return true;
    }
    if fuzzy_has(s, "CHANGE", 0.8) && !s.contains("CHARGE") {
        r.change = lp(s, true).0;
        return true;
    }
    if fuzzy_has(s, "CASH BACK", 0.8) || fuzzy_has(s, "CASHBACK", 0.8) {
        r.cash_back = lp(s, true).0;
        return true;
    }
    let padded = format!(" {s} ");
    if fuzzy_has(s, "TEND", 0.75)
        || fuzzy_has(s, "PAYMENT", 0.8)
        || fuzzy_has(s, "CHARGE", 0.85)
        || TENDER_WORDS
            .iter()
            .any(|w| s.starts_with(w) || padded.contains(&format!(" {w} ")))
    {
        let v = lp(s, true).0;
        if let Some(v) = v
            && !fuzzy_has(s, "TOTAL", 0.85)
        {
            let kind = TENDER_WORDS
                .iter()
                .find(|w| s.contains(*w))
                .copied()
                .unwrap_or(if s.contains("CASH") { "CASH" } else { "CARD" });
            r.tenders.push((kind.into(), v));
            return true;
        }
    }
    if TOTAL_LABEL.hit(s) || TOTAL_WORD.hit(s) || fuzzy_has(s, "TOTAL", 0.8) {
        let allow_comma = !r.lines.iter().any(|line| DOT_AMOUNT.hit(&norm(line)));
        if let Some(v) = price_with_comma(s, true, allow_comma)
            .ok()
            .and_then(|v| v.0)
        {
            r.total = Some(v);
        }
        return true;
    }
    false
}

fn before(s: &str, ps: isize) -> &str {
    if ps > 0 { &s[..ps as usize] } else { "" }
}

fn discount_on_last(r: &mut Reading, s: &str) -> bool {
    let (v, ps, _) = lp(s, false);
    if let Some(v) = v
        && !r.items.is_empty()
        && THREE.hit(before(s, ps))
    {
        let it = r.last_item();
        it.disc += v;
        it.raw = format!("{}\n{s}", it.raw);
        return true;
    }
    false
}

fn weight_or_qty(r: &mut Reading, s: &str) -> bool {
    if r.items.is_empty() {
        return false;
    }
    if let Some(m) = WEIGHT.caps(s) {
        let w = digits(group(&m, 1)).replace(',', ".");
        let unit = lp(group(&m, 2), false).0;
        let it = r.last_item();
        it.weight = Some((Dec::parse(&w).unwrap(), unit));
        it.raw = format!("{}\n{s}", it.raw);
        return true;
    }
    if let Some(m) = QTY.caps(s) {
        let q = ascii_int(group(&m, 1));
        let unit = lp(group(&m, 2), false).0;
        let it = r.last_item();
        it.qty = Some((q, unit));
        it.raw = format!("{}\n{s}", it.raw);
        return true;
    }
    false
}

fn flag_after(tail: &str) -> Option<String> {
    let after = match LEAD_JUNK.first_end(tail) {
        Some((_, e)) => &tail[e..],
        None => tail,
    };
    let c = after.chars().next()?;
    if c.is_alphabetic() {
        return Some(c.to_string());
    }
    match c {
        '0' => Some("O".into()),
        '8' => Some("B".into()),
        '5' => Some("S".into()),
        '1' => Some("I".into()),
        _ => None,
    }
}

pub fn starts_items(s: &str) -> bool {
    let (v, ps, _) = lp(s, false);
    v.is_some() && ps > 0 && THREE.hit(&s[..ps as usize]) && !HEADER_WORDS.hit(s)
}

fn compact_has(s: &str, w: &str) -> bool {
    s.replace(' ', "").contains(w)
}

fn item(desc: &str, raw: &str, price: Option<Cents>) -> Item {
    Item {
        desc: desc.into(),
        raw: raw.into(),
        price,
        ..Item::default()
    }
}

pub fn parse_walmart(engine: &str, lines: &[String]) -> Reading {
    let mut r = Reading::new(engine, "walmart", lines);
    let mut in_items = true;
    for raw in lines {
        let s = norm(raw);
        if s.is_empty() {
            continue;
        }
        if let Some(m) = WM_ST.caps(&s)
            && compact_has(&s, "ST#")
        {
            r.ident.setdefault("store_number", digits(group(&m, 1)));
        }
        if let Some(m) = WM_TC.caps(&s) {
            let tc = digits(group(&m, 1));
            if tc.len() == 20 {
                r.ident.setdefault("txn", tc);
            }
        }
        parse_dt(&mut r, &s);
        if in_items && is_subtotal(&s) {
            in_items = false;
        }
        if !in_items {
            parse_totals_line(&mut r, &s);
            continue;
        }
        if compact_has(&s, "ST#") || compact_has(&s, "TC#") {
            continue;
        }
        if let Some((tok, start, end)) = find_upc(&s) {
            let d = digits(&tok);
            let (mut upc, mut alt) = (None, None);
            if d.len() > 12 {
                alt = Some(d[d.len() - 12..].to_string());
            } else {
                upc = resolve_upc(&tok).or_else(|| (d.len() == 12).then(|| d.clone()));
            }
            let tail = &s[end..];
            let (price, ps, pe) = lp(tail, true);
            let flag = if pe >= 0 {
                flag_after(&tail[pe as usize..])
            } else {
                None
            };
            let fs = F_FLAG.hit(if ps >= 0 { &tail[..ps as usize] } else { tail });
            r.items.push(Item {
                upc,
                upc_alt: alt,
                flag,
                fs,
                ..item(s[..start].trim(), &s, price)
            });
            continue;
        }
        if weight_or_qty(&mut r, &s) {
            continue;
        }
        discount_on_last(&mut r, &s);
    }
    r
}

pub fn parse_target(engine: &str, lines: &[String]) -> Reading {
    let mut r = Reading::new(engine, "target", lines);
    let mut in_items = false;
    for raw in lines {
        let s = norm(raw);
        if s.is_empty() {
            continue;
        }
        if let Some(m) = TG_STORE.caps(&s) {
            r.ident.setdefault("store_number", digits(group(&m, 1)));
        }
        if let Some(m) = TG_REC.caps(&s) {
            let rec = digits(&group(&m, 1).replace('-', ""));
            if py::str_isdigit(&rec) && rec.len() >= 18 {
                r.ident.setdefault("txn", rec);
            }
        }
        parse_dt(&mut r, &s);
        if is_subtotal(&s) {
            in_items = false;
            r.subtotal = lp(&s, true).0;
            continue;
        }
        if let Some(code) = TG_CODE.caps(&s) {
            let c = group(&code, 1);
            if c.chars().filter(|c| c.is_ascii_digit()).count() >= 7 {
                in_items = true;
                let body = group(&code, 2);
                let (price, ps, _) = lp(body, true);
                let head = if ps >= 0 {
                    body[..ps as usize].trim()
                } else {
                    body
                };
                let fm = TG_FLAG.caps(head);
                let flag = fm.as_ref().map(|f| group(f, 1).to_string());
                let desc = match &fm {
                    Some(f) => head[..f.get(0).unwrap().start()].trim(),
                    None => head,
                };
                r.items.push(Item {
                    code: Some(digits(c)),
                    flag,
                    ..item(desc, &s, price)
                });
                continue;
            }
        }
        if in_items
            && (weight_or_qty(&mut r, &s) || discount_on_last(&mut r, &s) || TG_DEPT.hit(&s))
        {
            continue;
        }
        parse_totals_line(&mut r, &s);
    }
    r
}

pub fn parse_costco(engine: &str, lines: &[String]) -> Reading {
    let mut r = Reading::new(engine, "costco", lines);
    let mut in_items = true;
    for raw in lines {
        let s = norm(raw);
        if s.is_empty() {
            continue;
        }
        if let Some(m) = CO_WHSE.caps(&s) {
            r.ident
                .setdefault("store_number", format!("{:0>4}", digits(group(&m, 1))));
            if let Some(mt) = CO_TRN.caps(&s) {
                r.ident.setdefault(
                    "txn",
                    format!("{}-{}", digits(group(&mt, 1)), digits(group(&mt, 2))),
                );
            }
        }
        parse_dt(&mut r, &s);
        if in_items && is_subtotal(&s) {
            in_items = false;
        }
        if !in_items {
            parse_totals_line(&mut r, &s);
            continue;
        }
        if CO_SAVE.hit(&s) && !r.items.is_empty() {
            if let Some(v) = lp(&s, false).0 {
                let it = r.last_item();
                it.disc += v;
                it.raw = format!("{}\n{s}", it.raw);
            }
            continue;
        }
        if let Some(m) = CO_ITEM.caps(&s) {
            let c = group(&m, 1);
            if c.chars().filter(|c| c.is_ascii_digit()).count() >= 4 {
                let body = group(&m, 2);
                let (price, ps, pe) = lp(body, true);
                if price.is_some() {
                    let flag = flag_after(&body[pe as usize..]);
                    r.items.push(Item {
                        code: Some(digits(c)),
                        flag,
                        fs: s.starts_with("E "),
                        ..item(body[..ps as usize].trim(), &s, price)
                    });
                    continue;
                }
            }
        }
        weight_or_qty(&mut r, &s);
    }
    r
}

fn sloppy_ends(s: &str, ps: isize) -> &str {
    let ps = ps as usize;
    &s[ps.saturating_sub(2)..ps]
}

pub fn parse_samplemart(engine: &str, lines: &[String]) -> Reading {
    let mut r = Reading::new(engine, "samplemart", lines);
    let mut state = "head";
    for raw in lines {
        let s = norm(raw);
        if s.is_empty() {
            continue;
        }
        if let Some(m) = PB_STORE.caps(&s) {
            r.ident.setdefault("store_number", digits(group(&m, 1)));
        }
        if let Some(m) = PB_TRANS.caps(&s) {
            r.ident.setdefault("txn", digits(group(&m, 1)));
        }
        parse_dt(&mut r, &s);
        if state == "head" {
            if PB_RULE.hit(&s) || PB_STORE_LINE.hit(&s) {
                state = "items";
                continue;
            }
            if !starts_items(&s) {
                continue;
            }
            state = "items";
        }
        if state == "items" && (s.contains("ORDER TOTAL") || fuzzy_has(&s, "ORDER TOTAL", 0.85)) {
            state = "foot";
        }
        if state == "foot" {
            parse_totals_line(&mut r, &s);
            continue;
        }
        if RULER.hit(&s) || weight_or_qty(&mut r, &s) {
            continue;
        }
        let (v, ps, pe) = lp(&s, false);
        let Some(v) = v else { continue };
        if s.contains("PROMOTION")
            || fuzzy_has(&s, "PROMOTION", 0.8)
            || fuzzy_has(&s, "YOU SAVED", 0.8)
            || sloppy_ends(&s, ps).contains('-')
        {
            if !r.items.is_empty() {
                let it = r.last_item();
                it.disc += v;
                it.raw = format!("{}\n{s}", it.raw);
            }
            continue;
        }
        let after = s[pe as usize..].trim();
        let toks: Vec<&str> = after.split_whitespace().collect();
        let flag: String = toks.first().map_or("", |t| t).chars().take(2).collect();
        let fs = toks.contains(&"F");
        r.items.push(Item {
            flag: Some(flag),
            fs,
            ..item(s[..ps as usize].trim(), &s, Some(v))
        });
    }
    r
}

pub fn parse_generic(engine: &str, lines: &[String]) -> Reading {
    let mut r = Reading::new(engine, "generic", lines);
    let mut state = "head";
    for raw in lines {
        let s = norm(raw);
        if s.is_empty() {
            continue;
        }
        if let Some(m) = GN_TRANS.caps(&s) {
            r.ident.setdefault("txn", digits(group(&m, 1)));
        }
        if !r.ident.has("dt")
            && let Some(m) = GN_DATE.caps(&s)
            && let Some(v) = dt(
                group(&m, 1),
                group(&m, 2),
                group(&m, 3),
                group(&m, 4),
                group(&m, 5),
                None,
            )
        {
            r.ident.setdefault("dt", v);
        }
        parse_dt(&mut r, &s);
        if state == "head" {
            if GN_RULE.hit(&s) || fuzzy_has(&s, "TRANS", 0.8) {
                state = "items";
                continue;
            }
            if !starts_items(&s) {
                if !r.ident.has("name") && THREE.hit(&s) {
                    r.ident
                        .set("name", normalize_desc(&s).chars().take(40).collect());
                }
                continue;
            }
            state = "items";
        }
        if state == "items" && is_tax_line(&s) {
            parse_totals_line(&mut r, &s);
            continue;
        }
        if state == "items" && (is_subtotal(&s) || TOTAL_LABEL.hit(&s)) {
            state = "foot";
        }
        if state == "foot" {
            parse_totals_line(&mut r, &s);
            continue;
        }
        if RULER.hit(&s) || weight_or_qty(&mut r, &s) {
            continue;
        }
        let (v, ps, pe) = lp(&s, false);
        let Some(v) = v else { continue };
        if s.contains("COUPON")
            || fuzzy_has(&s, "COUPON", 0.75)
            || sloppy_ends(&s, ps).contains('-')
        {
            if !r.items.is_empty() {
                let it = r.last_item();
                it.disc += v;
                it.raw = format!("{}\n{s}", it.raw);
            }
            continue;
        }
        let after = s[pe as usize..].trim();
        let flag = if after.starts_with(['T', 'I', '7']) {
            "T"
        } else {
            ""
        };
        r.items.push(Item {
            flag: Some(flag.into()),
            ..item(s[..ps as usize].trim(), &s, Some(v))
        });
    }
    r
}

pub fn parse(engine: &str, lines: &[String], template: Option<&str>) -> Reading {
    match template.unwrap_or_else(|| detect_template(lines)) {
        "walmart" => parse_walmart(engine, lines),
        "target" => parse_target(engine, lines),
        "costco" => parse_costco(engine, lines),
        "samplemart" => parse_samplemart(engine, lines),
        _ => parse_generic(engine, lines),
    }
}

#[cfg(test)]
mod grouped_totals {
    use super::*;

    fn reading(footer: &str, comma: bool) -> Reading {
        let mut lines = [
            "BEAN CAFE",
            "DATE 06/02/2030 TIME 14:05",
            "----------------",
            "COFFEE 4.25",
            "SUBTOTAL 4.25",
        ]
        .map(str::to_string)
        .to_vec();
        if comma {
            for line in &mut lines {
                *line = line.replace("4.25", "4,25");
            }
        }
        lines.push(footer.into());
        parse("ocr", &lines, None)
    }

    #[test]
    fn grouped_totals_and_malformed_refusals() {
        for (footer, expected) in [
            ("TOTAL 1,030.00", Some(103000)),
            ("TOTAL 12,345.67", Some(1234567)),
            ("TOTAL 1,234,567.89", Some(123456789)),
            ("TOTAL 1,03.00", None),
            ("TOTAL 5,70", None),
            ("TOTAL 1.030,00", None),
        ] {
            assert_eq!(
                reading(footer, false).total.map(|c| c.0),
                expected,
                "{footer}"
            );
        }
    }

    #[test]
    fn ocr_amounts_and_receipt_dates() {
        for (text, want) in [
            ("TOTAL 1,030.00", "1,030.00"),
            ("SKU 1,234 CAFE 5.00", "5.00"),
        ] {
            let (_, start, end) = last_price(text, true).unwrap();
            assert_eq!(&text[start as usize..end as usize], want);
        }
        for raw in ["10,30", "1030", "1O.3O", "10:30", "10.300"] {
            assert_eq!(
                last_price(&format!("TOTAL {raw}"), true).unwrap().0,
                Some(Cents(1030)),
                "{raw}"
            );
        }
        assert_eq!(reading("TOTAL 10,30", true).total, Some(Cents(1030)));
        assert_eq!(reading("TOTAL 1030", false).total, Some(Cents(1030)));
        assert_eq!(last_price("TOTAL 1030", false).unwrap().0, None);
        assert_eq!(last_price("TOTAL 12345.67", true).unwrap().0, None);
        assert_eq!(
            last_price("FEE 1,234.56 OTHER 12345.67", true).unwrap().0,
            Some(Cents(123456))
        );
        assert_eq!(reading("AMOUNT DUE 5.25", false).total, Some(Cents(525)));
        let lines = [
            "BEAN CAFE",
            "DATE 2026-10-19",
            "COFFEE 4.25",
            "SUBTOTAL 4.25",
            "TOTAL 5.25",
        ]
        .map(str::to_string);
        assert_eq!(
            parse("ocr", &lines, None)
                .ident
                .get("dt")
                .map(String::as_str),
            Some("2026-10-19T00:00")
        );
    }
    #[test]
    fn reviewed_comma_boundaries_and_grouped_nodot_refusal() {
        for label in [
            "TOTAL", "SUBTOTAL", "TAX", "VISA", "CASH", "CHANGE", "COFFEE",
        ] {
            for raw in [
                "1,03O.00",
                "1,03O:00",
                "1,03O,00",
                "1 030,00",
                "12 345,67",
                "2 100,00",
            ] {
                assert_eq!(
                    last_price(&format!("{label} {raw}"), true).unwrap().0,
                    None,
                    "{label} {raw}"
                );
            }
        }
        for (line, value) in [
            ("TAX 1 0,62", 62),
            ("COFFEE 2 4,25", 425),
            ("VISA 1234 5,70", 570),
            ("BAG 0 0,10", 10),
        ] {
            assert_eq!(
                last_price(line, true).unwrap().0,
                Some(Cents(value)),
                "{line}"
            );
        }
        for line in ["TOTAL 1,234", "TOTAL 12,345", "TOTAL 1,234,567"] {
            assert_eq!(last_price(line, true).unwrap().0, None, "{line}");
        }
    }
}

#[cfg(test)]
mod merchant_detection {
    #[test]
    fn ordinary_mart_receipt_keeps_its_items() {
        let lines = ["CEREAL MART", "DATE 2030-06-15", "----------------", "TOTAL CEREAL 4.25", "SUBTOTAL 4.25", "TAX 0.25", "AMOUNT DUE 4.50"].map(str::to_string);
        let reading = super::parse("ocr", &lines, None);
        assert_eq!(reading.template, "generic");
        assert_eq!(reading.items.len(), 1);
        assert_eq!(reading.items[0].desc, "TOTAL CEREAL");
        assert_eq!(reading.items[0].price, Some(money_core::Cents(425)));
    }

    #[test]
    fn walmart_header_with_ocr_spacing_uses_its_parser() {
        assert_eq!(super::detect_template(&["WAL MART".to_string()]), "walmart");
        assert_eq!(super::detect_template(&["WALMART".to_string()]), "walmart");
    }
}
