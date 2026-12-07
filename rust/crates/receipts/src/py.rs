use std::sync::LazyLock;

use fancy_regex::{Captures, Regex};
use unicode_normalization::UnicodeNormalization;

use crate::pytables::{DECIMAL, DIGIT, SPACE, UPPER, WORD};

fn within(t: &[(u32, u32)], c: char) -> bool {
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
    within(SPACE, c)
}

pub fn isdigit(c: char) -> bool {
    within(DIGIT, c)
}

pub fn decimal(c: char) -> Option<u32> {
    let c = c as u32;
    DECIMAL
        .iter()
        .find(|&&(a, b, _)| a <= c && c <= b)
        .map(|&(a, _, v)| v + c - a)
}

pub fn str_isdigit(s: &str) -> bool {
    !s.is_empty() && s.chars().all(isdigit)
}

pub fn int_digits(s: &str) -> Result<i64, Err> {
    let mut v: i64 = 0;
    for c in s.chars() {
        let d = decimal(c).ok_or(Err::ValueError)?;
        v = v
            .checked_mul(10)
            .and_then(|v| v.checked_add(d as i64))
            .ok_or(Err::Overflow)?;
    }
    Ok(v)
}

pub fn strip(s: &str) -> &str {
    s.trim_matches(isspace)
}

pub fn upper(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        if c.is_ascii() {
            out.push(c.to_ascii_uppercase());
        } else {
            match UPPER.binary_search_by_key(&(c as u32), |&(k, _)| k) {
                Ok(i) => out.push_str(UPPER[i].1),
                Err(_) => out.push(c),
            }
        }
    }
    out
}

pub fn nfkc(s: &str) -> String {
    if s.is_ascii() {
        s.to_string()
    } else {
        s.nfkc().collect()
    }
}

pub fn ascii_squash(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut gap = false;
    for c in s.chars() {
        if (' '..='~').contains(&c) && c != ' ' {
            if gap && !out.is_empty() {
                out.push(' ');
            }
            gap = false;
            out.push(c);
        } else {
            gap = true;
        }
    }
    out
}

pub fn char_len(s: &str) -> usize {
    s.chars().count()
}

pub fn char_at(s: &str, byte: usize) -> usize {
    s[..byte].chars().count()
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Err {
    ValueError,
    Overflow,
    InvalidOperation,
}

impl Err {
    pub fn name(self) -> &'static str {
        match self {
            Err::ValueError => "ValueError",
            Err::Overflow => "OverflowError",
            Err::InvalidOperation => "InvalidOperation",
        }
    }
}

fn class(t: &[(u32, u32)]) -> String {
    t.iter()
        .map(|&(a, b)| {
            if a == b {
                format!("\\x{{{a:X}}}")
            } else {
                format!("\\x{{{a:X}}}-\\x{{{b:X}}}")
            }
        })
        .collect()
}

fn decimal_class() -> String {
    DECIMAL
        .iter()
        .map(|&(a, b, _)| format!("\\x{{{a:X}}}-\\x{{{b:X}}}"))
        .collect()
}

struct Dialect {
    space: String,
    digit: String,
    word: String,
}

static UNI: LazyLock<Dialect> = LazyLock::new(|| Dialect {
    space: class(SPACE),
    digit: decimal_class(),
    word: class(WORD),
});
static ASCII: LazyLock<Dialect> = LazyLock::new(|| Dialect {
    space: "\\t\\n\\x0B\\x0C\\r\\x1C-\\x1F ".into(),
    digit: "0-9".into(),
    word: "0-9A-Za-z_".into(),
});

fn translate(p: &str, d: &Dialect) -> String {
    let mut out = String::with_capacity(p.len() * 2);
    let mut in_class = false;
    let mut it = p.chars().peekable();
    while let Some(c) = it.next() {
        match c {
            '\\' => {
                let e = it.next().expect("dangling escape");
                let set = match e.to_ascii_lowercase() {
                    's' => Some(&d.space),
                    'd' => Some(&d.digit),
                    'w' => Some(&d.word),
                    _ => None,
                };
                match (set, in_class) {
                    (Some(s), true) => {
                        assert!(
                            e.is_ascii_lowercase(),
                            "negated class escape inside a class"
                        );
                        out.push_str(s);
                    }
                    (Some(s), false) => {
                        out.push_str(if e.is_ascii_lowercase() { "[" } else { "[^" });
                        out.push_str(s);
                        out.push(']');
                    }
                    (None, false) if e == 'b' => {
                        let w = &d.word;
                        out.push_str(&format!("(?:(?<=[{w}])(?![{w}])|(?<![{w}])(?=[{w}]))"));
                    }
                    _ => {
                        out.push('\\');
                        out.push(e);
                    }
                }
            }
            '[' if !in_class => {
                in_class = true;
                out.push('[');
                if it.peek() == Some(&'^') {
                    out.push(it.next().unwrap());
                }
            }
            ']' if in_class => {
                in_class = false;
                out.push(']');
            }
            '$' if !in_class => out.push_str("(?=\\n?\\z)"),
            _ => out.push(c),
        }
    }
    out
}

pub struct Rx {
    uni: Regex,
    ascii: Regex,
}

impl Rx {
    fn build(p: &str) -> Rx {
        Rx {
            uni: Regex::new(&translate(p, &UNI)).unwrap(),
            ascii: Regex::new(&translate(p, &ASCII)).unwrap(),
        }
    }

    pub fn new(p: &str) -> Rx {
        Rx::build(p)
    }

    pub fn at_start(p: &str) -> Rx {
        Rx::build(&format!("^(?:{p})"))
    }

    pub fn full(p: &str) -> Rx {
        Rx::build(&format!("^(?:{p})\\z"))
    }

    fn pick(&self, s: &str) -> &Regex {
        if s.is_ascii() { &self.ascii } else { &self.uni }
    }

    pub fn caps<'s>(&self, s: &'s str) -> Option<Captures<'s>> {
        self.pick(s).captures(s).expect("regex backtrack limit")
    }

    pub fn hit(&self, s: &str) -> bool {
        self.pick(s).is_match(s).expect("regex backtrack limit")
    }

    pub fn all<'s>(&self, s: &'s str) -> Vec<Captures<'s>> {
        self.pick(s)
            .captures_iter(s)
            .map(|c| c.expect("regex backtrack limit"))
            .collect()
    }

    pub fn first_end(&self, s: &str) -> Option<(usize, usize)> {
        self.pick(s)
            .find(s)
            .expect("regex backtrack limit")
            .map(|m| (m.start(), m.end()))
    }
}

pub fn group<'s>(c: &Captures<'s>, i: usize) -> &'s str {
    c.get(i).map_or("", |m| m.as_str())
}

pub fn named<'s>(c: &Captures<'s>, n: &str) -> Option<&'s str> {
    c.name(n).map(|m| m.as_str())
}

macro_rules! rx {
    ($name:ident, $kind:ident, $p:expr) => {
        static $name: std::sync::LazyLock<$crate::py::Rx> =
            std::sync::LazyLock::new(|| $crate::py::Rx::$kind(&$p));
    };
    ($name:ident, $p:expr) => {
        rx!($name, new, $p);
    };
}
pub(crate) use rx;
