use super::Stop;
use serde_json::Value;

fn printable(c: char) -> bool {
    let u = c as u32;
    !(u < 0x20
        || (0x7f..=0xa0).contains(&u)
        || u == 0xad
        || u == 0x1680
        || (0x2000..=0x200f).contains(&u)
        || (0x2028..=0x202f).contains(&u)
        || (0x205f..=0x2064).contains(&u)
        || (0x2066..=0x206f).contains(&u)
        || u == 0x3000
        || (0xe000..=0xf8ff).contains(&u)
        || u == 0xfeff
        || (0xfff9..=0xfffb).contains(&u)
        || (0xe0000..=0xe007f).contains(&u)
        || u >= 0xf0000)
}

pub fn repr_str(s: &str) -> String {
    let q = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::new();
    out.push(q);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\t' => out.push_str("\\t"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            c if c == q => {
                out.push('\\');
                out.push(c);
            }
            c if printable(c) => out.push(c),
            c if (c as u32) < 0x100 => out.push_str(&format!("\\x{:02x}", c as u32)),
            c if (c as u32) < 0x10000 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push_str(&format!("\\U{:08x}", c as u32)),
        }
    }
    out.push(q);
    out
}

pub fn dollars(cents: i64) -> String {
    format!("{:.2}", cents as f64 / 100.0)
}

pub fn bind(v: &Value) -> Result<rusqlite::types::Value, Stop> {
    match v {
        Value::Array(_) | Value::Object(_) => Err(Stop("sqlite3.ProgrammingError: Error binding parameter: type is not supported".into())),
        other => Ok(views::db::sql_value(other)),
    }
}

pub fn dumps(v: &Value) -> String {
    views::json::dumps_spaced(v)
}

pub fn iso_error(s: &str) -> String {
    let b = s.as_bytes();
    let num = |r: std::ops::Range<usize>| -> Option<u32> {
        let t = b.get(r)?;
        t.iter().all(u8::is_ascii_digit).then(|| t.iter().fold(0, |a, c| a * 10 + (c - b'0') as u32))
    };
    let ymd = match b.len() {
        10 if b[4] == b'-' && b[7] == b'-' => num(0..4).zip(num(5..7)).zip(num(8..10)),
        8 => num(0..4).zip(num(4..6)).zip(num(6..8)),
        _ => None,
    };
    if let Some(((y, m), d)) = ymd {
        if y == 0 {
            return "year must be in 1..9999, not 0".into();
        }
        if !(1..=12).contains(&m) {
            return format!("month must be in 1..12, not {m}");
        }
        let leap = y % 4 == 0 && (y % 100 != 0 || y % 400 == 0);
        let dim = [31, if leap { 29 } else { 28 }, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m as usize - 1];
        if !(1..=dim).contains(&d) {
            return format!("day {d} must be in range 1..{dim} for month {m} in year {y}");
        }
    }
    format!("Invalid isoformat string: {}", repr_str(s))
}
