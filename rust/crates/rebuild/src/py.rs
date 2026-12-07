
use crate::Error;
use crate::pyclass;
use fancy_regex::Regex;
use money_core::{Cents, Day};
use serde_json::{Map, Value};

pub type Obj = Map<String, Value>;
pub type FastIndexMap<K, V> = indexmap::IndexMap<K, V, foldhash::fast::RandomState>;
pub static NULL: Value = Value::Null;

pub trait Py {
    fn at(&self, k: &str) -> &Value;
    fn has(&self, k: &str) -> bool;
    fn t(&self, k: &str) -> bool {
        truthy(self.at(k))
    }
    fn s(&self, k: &str) -> &str {
        self.at(k).as_str().unwrap_or("")
    }
    fn os(&self, k: &str) -> Option<&str> {
        self.at(k).as_str()
    }
    fn i(&self, k: &str) -> i64 {
        int_of(self.at(k))
    }
    fn c(&self, k: &str) -> Cents {
        Cents(self.i(k))
    }
}

impl Py for Value {
    fn at(&self, k: &str) -> &Value {
        self.get(k).unwrap_or(&NULL)
    }
    fn has(&self, k: &str) -> bool {
        self.get(k).is_some()
    }
}

impl Py for Obj {
    fn at(&self, k: &str) -> &Value {
        self.get(k).unwrap_or(&NULL)
    }
    fn has(&self, k: &str) -> bool {
        self.contains_key(k)
    }
}

pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

pub fn int_of(v: &Value) -> i64 {
    match v {
        Value::Number(n) => n.as_i64().unwrap_or_else(|| n.as_f64().map_or(0, |f| f as i64)),
        Value::Bool(b) => *b as i64,
        _ => 0,
    }
}

pub fn obj(v: &Value) -> &Obj {
    static EMPTY: std::sync::LazyLock<Obj> = std::sync::LazyLock::new(Obj::new);
    v.as_object().unwrap_or(&EMPTY)
}

pub fn obj_mut(v: &mut Value) -> &mut Obj {
    if !v.is_object() {
        *v = Value::Object(Obj::new());
    }
    v.as_object_mut().expect("object")
}

pub fn arr(v: &Value) -> &[Value] {
    v.as_array().map(Vec::as_slice).unwrap_or(&[])
}

pub fn or<'a>(a: &'a Value, b: &'a Value) -> &'a Value {
    if truthy(a) { a } else { b }
}

pub fn sum(it: impl IntoIterator<Item = Cents>) -> Result<Cents, Error> {
    Ok(Cents::try_sum(it)?)
}

pub fn add(a: Cents, b: Cents) -> Result<Cents, Error> {
    Ok(a.checked_add(b)?)
}

pub fn sub(a: Cents, b: Cents) -> Result<Cents, Error> {
    Ok(a.checked_sub(b)?)
}

pub fn neg(a: Cents) -> Result<Cents, Error> {
    Ok(a.checked_neg()?)
}

pub fn abs(a: Cents) -> Result<Cents, Error> {
    Ok(a.checked_abs()?)
}

fn in_table(t: &[(u32, u32)], c: char) -> bool {
    let c = c as u32;
    t.binary_search_by(|&(a, b)| {
        if b < c {
            std::cmp::Ordering::Less
        } else if a > c {
            std::cmp::Ordering::Greater
        } else {
            std::cmp::Ordering::Equal
        }
    })
    .is_ok()
}

pub fn isspace(c: char) -> bool {
    in_table(pyclass::ISSPACE, c)
}

pub fn isdigit(c: char) -> bool {
    in_table(pyclass::ISDIGIT, c)
}

pub fn decimal(c: char) -> Option<u32> {
    let cp = c as u32;
    pyclass::DIGIT.iter().find(|&&(a, b)| a <= cp && cp <= b).map(|&(a, _)| (cp - a) % 10)
}

pub fn strip(s: &str) -> &str {
    s.trim_matches(isspace)
}

pub fn str_isdigit(s: &str) -> bool {
    !s.is_empty() && s.chars().all(isdigit)
}

pub fn slice(s: &str, a: isize, b: Option<isize>) -> &str {
    let n = s.chars().count() as isize;
    let fix = |i: isize| if i < 0 { (n + i).max(0) } else { i.min(n) };
    let (a, b) = (fix(a), fix(b.unwrap_or(n)));
    if a >= b {
        return "";
    }
    let mut idx = s.char_indices().map(|(i, _)| i).chain(std::iter::once(s.len()));
    let start = idx.nth(a as usize).unwrap_or(s.len());
    let end = if b >= n { s.len() } else { s.char_indices().nth(b as usize).map_or(s.len(), |(i, _)| i) };
    &s[start..end]
}

pub fn head(s: &str, n: usize) -> &str {
    if s.len() <= n {
        return s;
    }
    if s.as_bytes()[..n].is_ascii() {
        return &s[..n];
    }
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

pub fn int_str(s: &str) -> Result<i64, Error> {
    let t = strip(s);
    let (neg, body) = match t.chars().next() {
        Some('-') => (true, &t[1..]),
        Some('+') => (false, &t[1..]),
        _ => (false, t),
    };
    if body.is_empty() {
        return Err(Error::Py("ValueError"));
    }
    let mut v: i128 = 0;
    let mut prev_us = true;
    for c in body.chars() {
        if c == '_' {
            if prev_us {
                return Err(Error::Py("ValueError"));
            }
            prev_us = true;
            continue;
        }
        let d = decimal(c).ok_or(Error::Py("ValueError"))?;
        v = v * 10 + d as i128;
        if v > i64::MAX as i128 + 1 {
            return Err(Error::Py("OverflowError"));
        }
        prev_us = false;
    }
    if prev_us {
        return Err(Error::Py("ValueError"));
    }
    let v = if neg { -v } else { v };
    i64::try_from(v).map_err(|_| Error::Py("OverflowError"))
}

#[derive(Clone, Copy, Debug)]
pub enum Num {
    Int(i64),
    Float(f64),
}

impl Num {
    pub fn f(self) -> f64 {
        match self {
            Num::Int(i) => i as f64,
            Num::Float(f) => f,
        }
    }
    pub fn trunc(self) -> i64 {
        match self {
            Num::Int(i) => i,
            Num::Float(f) => f.trunc() as i64,
        }
    }
}

pub fn median(vals: impl IntoIterator<Item = i64>) -> Result<Num, Error> {
    let mut v: Vec<i64> = vals.into_iter().collect();
    if v.is_empty() {
        return Err(Error::Py("StatisticsError"));
    }
    v.sort_unstable();
    let n = v.len();
    Ok(if n % 2 == 1 { Num::Int(v[n / 2]) } else { Num::Float((v[n / 2 - 1] as i128 + v[n / 2] as i128) as f64 / 2.0) })
}

pub fn round_half_even(x: f64) -> i64 {
    x.round_ties_even() as i64
}

pub fn fmt_dollars(cents: Cents) -> String {
    let (neg, whole, frac) = cents.parts();
    let sign = if neg { "-" } else { "" };
    if cents.0.unsigned_abs() >= 10000 {
        let w = if frac > 50 || (frac == 50 && whole % 2 == 1) { whole + 1 } else { whole };
        format!("${sign}{}", thousands(w))
    } else {
        format!("${sign}{}.{frac:02}", thousands(whole))
    }
}

pub fn thousands(n: u64) -> String {
    let s = n.to_string();
    let mut out = String::with_capacity(s.len() + s.len() / 3);
    for (i, c) in s.chars().enumerate() {
        if i > 0 && (s.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}

pub fn day10(s: &str) -> Result<Day, Error> {
    Day::parse_iso(head(s, 10)).map_err(|_| Error::Py("ValueError"))
}

pub fn day_of(v: &Value) -> Result<Day, Error> {
    match v.as_str() {
        Some(s) => day10(s),
        None => Err(Error::Py("TypeError")),
    }
}

pub fn iso(d: Day) -> String {
    d.iso()
}

pub fn add_days(d: Day, n: i64) -> Result<Day, Error> {
    d.add_days(n).map_err(|_| Error::Py("OverflowError"))
}

pub fn date(y: i64, m: i64, d: i64) -> Result<Day, Error> {
    if !(1..=9999).contains(&y) || !(1..=12).contains(&m) || !(1..=31).contains(&d) {
        return Err(Error::Py("ValueError"));
    }
    Day::from_ymd(y as i32, m as u32, d as u32).map_err(|_| Error::Py("ValueError"))
}

pub fn month_end(y: i64, m: i64) -> Result<Day, Error> {
    add_days(if m == 12 { date(y + 1, 1, 1)? } else { date(y, m + 1, 1)? }, -1)
}

pub fn datetime_iso(s: &str) -> Option<(i128, bool)> {
    let mut buf = ['\0'; 40];
    if s.is_ascii() && s.len() <= buf.len() {
        for (c, b) in buf.iter_mut().zip(s.bytes()) {
            *c = b as char;
        }
        return datetime_chars(&buf[..s.len()]);
    }
    datetime_chars(&s.chars().collect::<Vec<_>>())
}

fn datetime_chars(chars: &[char]) -> Option<(i128, bool)> {
    if chars.len() < 7 {
        return None;
    }
    let date_len = date_part_len(chars)?;
    let mut dbuf = [0u8; 40];
    let mut n = 0;
    for c in &chars[..date_len] {
        n += c.encode_utf8(&mut dbuf[n..]).len();
    }
    let day = Day::parse_iso(std::str::from_utf8(&dbuf[..n]).expect("utf8")).ok()?;
    let mut micros = (day.ordinal() as i128) * 86_400_000_000;
    if chars.len() == date_len {
        return Some((micros, false));
    }
    let rest = &chars[date_len + 1..];
    let (t, off) = parse_time(rest)?;
    micros += t;
    match off {
        Some(o) => Some((micros - o, true)),
        None => Some((micros, false)),
    }
}

fn date_part_len(c: &[char]) -> Option<usize> {
    let digit = |i: usize| c.get(i).is_some_and(|x| x.is_ascii_digit());
    if c.get(4) == Some(&'-') {
        if c.get(5) == Some(&'W') {
            return Some(if c.get(8) == Some(&'-') { 10 } else { 8 });
        }
        return Some(10);
    }
    if c.get(4) == Some(&'W') {
        return Some(if c.len() > 7 && digit(7) { 8 } else { 7 });
    }
    if (0..8).all(digit) { Some(8) } else { None }
}

fn parse_time(c: &[char]) -> Option<(i128, Option<i128>)> {
    let tz_at = c.iter().position(|&x| x == '+' || x == '-' || x == 'Z');
    let (tpart, tz) = match tz_at {
        Some(i) => (&c[..i], Some(&c[i..])),
        None => (c, None),
    };
    let t = parse_hms(tpart)?;
    let off = match tz {
        None => None,
        Some(z) if z == ['Z'] => Some(0),
        Some(z) => {
            let sign: i128 = if z[0] == '-' { -1 } else { 1 };
            let body = &z[1..];
            if body.is_empty() {
                return None;
            }
            Some(sign * parse_hms(body)?)
        }
    };
    Some((t, off))
}

fn parse_hms(c: &[char]) -> Option<i128> {
    let num = |s: &[char]| -> Option<i128> {
        if s.is_empty() || !s.iter().all(|x| x.is_ascii_digit()) {
            return None;
        }
        Some(s.iter().fold(0, |v, &d| v * 10 + (d as i128 - '0' as i128)))
    };
    let (main, frac) = match c.iter().position(|&x| x == '.' || x == ',') {
        Some(i) => (&c[..i], Some(&c[i + 1..])),
        None => (c, None),
    };
    let colon = main.contains(&':');
    let parts: Vec<&[char]> = if colon {
        main.split(|&x| x == ':').collect()
    } else {
        main.chunks(2).collect()
    };
    if parts.is_empty() || parts.len() > 3 || parts.iter().any(|p| p.len() != 2) {
        return None;
    }
    let h = num(parts[0])?;
    let m = parts.get(1).map_or(Some(0), |p| num(p))?;
    let sec = parts.get(2).map_or(Some(0), |p| num(p))?;
    if h > 23 || m > 59 || sec > 59 {
        return None;
    }
    let mut us: i128 = 0;
    if let Some(f) = frac {
        if parts.len() != 3 || f.is_empty() || !f.iter().all(|x| x.is_ascii_digit()) {
            return None;
        }
        us = (0..6).fold(0, |v, i| v * 10 + f.get(i).map_or(0, |&d| d as i128 - '0' as i128));
    }
    Some(((h * 60 + m) * 60 + sec) * 1_000_000 + us)
}

pub fn re(pat: &str) -> Regex {
    Regex::new(&translate(pat, false)).expect("pattern")
}

pub struct Re {
    full: Regex,
    ascii: Regex,
}

impl Re {
    pub fn new(pat: &str) -> Re {
        Re { full: re(pat), ascii: Regex::new(&translate(pat, true)).expect("pattern") }
    }

    pub fn sub_all(&self, s: &str, repl: &str) -> String {
        sub_all(if s.is_ascii() { &self.ascii } else { &self.full }, s, repl)
    }
}

fn class(t: &[(u32, u32)], ascii: bool) -> String {
    let mut s = String::new();
    for &(a, b) in t {
        let b = if ascii { b.min(0x7f) } else { b };
        if a > b {
            continue;
        }
        if a == b {
            s += &format!("\\x{{{a:x}}}");
        } else {
            s += &format!("\\x{{{a:x}}}-\\x{{{b:x}}}");
        }
    }
    s
}

fn translate(pat: &str, ascii: bool) -> String {
    let w = class(pyclass::WORD, ascii);
    let d = class(pyclass::DIGIT, ascii);
    let sp = class(pyclass::SPACE, ascii);
    let boundary = if ascii { r"\b".to_string() } else { format!("(?:(?<=[{w}])(?![{w}])|(?<![{w}])(?=[{w}]))") };
    let mut out = String::new();
    let mut in_class = false;
    let mut it = pat.chars().peekable();
    while let Some(c) = it.next() {
        if c == '\\' {
            let n = it.next().expect("escape");
            let piece = match (n, in_class) {
                ('w', false) => format!("[{w}]"),
                ('W', false) => format!("[^{w}]"),
                ('d', false) => format!("[{d}]"),
                ('D', false) => format!("[^{d}]"),
                ('s', false) => format!("[{sp}]"),
                ('S', false) => format!("[^{sp}]"),
                ('b', false) => boundary.clone(),
                ('w', true) => w.clone(),
                ('d', true) => d.clone(),
                ('s', true) => sp.clone(),
                (o, _) => format!("\\{o}"),
            };
            out += &piece;
            continue;
        }
        if c == '[' && !in_class {
            in_class = true;
            out.push(c);
            if it.peek() == Some(&'^') {
                out.push(it.next().unwrap());
            }
            if it.peek() == Some(&']') {
                it.next();
                out += "\\]";
            }
            continue;
        }
        if c == ']' && in_class {
            in_class = false;
        }
        out.push(c);
    }
    out
}

pub fn sub_all(r: &Regex, s: &str, repl: &str) -> String {
    r.replace_all(s, fancy_regex::NoExpand(repl)).into_owned()
}

pub struct Picker<'v, const N: usize> {
    keys: [&'static str; N],
    layout: Vec<(&'v str, Option<usize>)>,
}

impl<'v, const N: usize> Picker<'v, N> {
    pub fn new(keys: [&'static str; N]) -> Self {
        Picker { keys, layout: Vec::new() }
    }

    pub fn pick(&mut self, row: &'v Value) -> [Option<&'v Value>; N] {
        let mut out = [None; N];
        for (j, (k, v)) in obj(row).iter().enumerate() {
            let f = match self.layout.get(j) {
                Some(&(lk, f)) if same(lk, k) => f,
                _ => {
                    let f = self.keys.iter().position(|x| x == k);
                    self.layout.truncate(j);
                    self.layout.push((k.as_str(), f));
                    f
                }
            };
            if let Some(f) = f {
                out[f] = Some(v);
            }
        }
        out
    }
}

pub fn set_tail<const N: usize>(o: &mut Obj, keys: [&str; N], vals: [Value; N]) {
    let n = o.len();
    if n >= N && o.keys().skip(n - N).zip(keys).all(|(k, want)| same(k, want)) {
        for (slot, v) in o.values_mut().skip(n - N).zip(vals) {
            *slot = v;
        }
    } else {
        for (k, v) in keys.into_iter().zip(vals) {
            o.insert(k.to_string(), v);
        }
    }
}

#[inline]
fn same(a: &str, b: &str) -> bool {
    let (a, b) = (a.as_bytes(), b.as_bytes());
    let n = a.len();
    if n != b.len() {
        return false;
    }
    let word = |s: &[u8], i: usize| u64::from_le_bytes(s[i..i + 8].try_into().expect("8 bytes"));
    match n {
        0..8 => a.iter().zip(b).all(|(x, y)| x == y),
        8..=16 => word(a, 0) == word(b, 0) && word(a, n - 8) == word(b, n - 8),
        _ => a == b,
    }
}

pub fn order<K: Ord>(keys: &[K]) -> Vec<usize> {
    let mut order: Vec<usize> = (0..keys.len()).collect();
    order.sort_by(|&a, &b| keys[a].cmp(&keys[b]));
    order
}

pub fn permute<T>(v: Vec<T>, order: Vec<usize>) -> Vec<T> {
    let mut slots: Vec<Option<T>> = v.into_iter().map(Some).collect();
    order.into_iter().map(|i| slots[i].take().expect("index")).collect()
}

pub fn max_by<T, K: PartialOrd>(xs: &[T], k: impl Fn(&T) -> K) -> Option<&T> {
    let mut best: Option<(&T, K)> = None;
    for x in xs {
        let kx = k(x);
        if best.as_ref().is_none_or(|(_, kb)| kx > *kb) {
            best = Some((x, kx));
        }
    }
    best.map(|(x, _)| x)
}

pub fn min_by<T, K: PartialOrd>(xs: &[T], k: impl Fn(&T) -> K) -> Option<&T> {
    let mut best: Option<(&T, K)> = None;
    for x in xs {
        let kx = k(x);
        if best.as_ref().is_none_or(|(_, kb)| kx < *kb) {
            best = Some((x, kx));
        }
    }
    best.map(|(x, _)| x)
}

pub fn opt_str(s: Option<&str>) -> Value {
    s.map_or(Value::Null, |x| Value::String(x.to_string()))
}
