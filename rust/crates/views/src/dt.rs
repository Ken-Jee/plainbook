use money_core::Day;
use std::time::{SystemTime, UNIX_EPOCH};

const DAY_US: i64 = 86_400_000_000;
const EPOCH_ORD: i64 = 719_163;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Dt {
    pub ord: i64,
    pub us: i64,
    pub off: Option<i64>,
}

fn digits(b: &[u8], at: usize, n: usize) -> Option<i64> {
    let t = b.get(at..at + n)?;
    t.iter().all(u8::is_ascii_digit).then(|| t.iter().fold(0, |a, c| a * 10 + (c - b'0') as i64))
}

fn separator(b: &[u8]) -> usize {
    let len = b.len();
    if len == 7 {
        return 7;
    }
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    if at(4) == b'-' {
        if at(5) == b'W' {
            if len > 8 && at(8) == b'-' {
                if len > 10 && at(10).is_ascii_digit() { 8 } else { 10 }
            } else {
                8
            }
        } else {
            10
        }
    } else if at(4) == b'W' {
        let mut idx = 7;
        while idx < len && at(idx).is_ascii_digit() {
            idx += 1;
        }
        if idx < 9 {
            idx
        } else if idx % 2 == 0 {
            7
        } else {
            8
        }
    } else {
        8
    }
}

fn date_part(b: &[u8], end: usize) -> Option<(i64, i64, i64, bool)> {
    let year = digits(b, 0, 4)?;
    let sep = b.get(4) == Some(&b'-');
    let mut p = 4 + sep as usize;
    if b.get(p) == Some(&b'W') {
        p += 1;
        let week = digits(b, p, 2)?;
        p += 2;
        let dow = if p < end {
            if sep {
                if b.get(p) != Some(&b'-') {
                    return None;
                }
                p += 1;
            }
            digits(b, p, 1)?
        } else {
            1
        };
        let d = Day::from_iso_week(year as i32, week as i32, dow as i32).ok()?;
        let (y, m, dd) = d.ymd();
        return Some((y as i64, m as i64, dd as i64, true));
    }
    let month = digits(b, p, 2)?;
    p += 2;
    if sep {
        if b.get(p) != Some(&b'-') {
            return None;
        }
        p += 1;
    }
    let day = digits(b, p, 2)?;
    Some((year, month, day, false))
}

fn hms(b: &[u8], start: usize, end: usize) -> Option<([i64; 4], bool)> {
    let at = |i: usize| b.get(i).copied().unwrap_or(0);
    let mut v = [0i64; 4];
    let mut p = start;
    let mut has_sep = true;
    let mut i = 0;
    while i < 3 {
        v[i] = digits(b, p, 2)?;
        p += 2;
        let c = at(p);
        p += 1;
        if i == 0 {
            has_sep = c == b':';
        }
        if c == b'.' || c == b',' {
            if i < 2 {
                return None;
            }
            break;
        }
        if p >= end {
            return Some((v, c != 0));
        }
        if has_sep && c == b':' {
            if i == 2 {
                return None;
            }
        } else if !has_sep {
            p -= 1;
        } else {
            return None;
        }
        i += 1;
    }
    let to_parse = (end - p).min(6);
    if to_parse == 0 {
        return None;
    }
    let mut us = digits(b, p, to_parse)?;
    for _ in to_parse..6 {
        us *= 10;
    }
    v[3] = us;
    p += to_parse;
    while at(p).is_ascii_digit() {
        p += 1;
    }
    Some((v, at(p) != 0))
}

impl Dt {
    pub fn parse(s: &str) -> Option<Dt> {
        let b = s.as_bytes();
        if s.chars().count() < 7 {
            return None;
        }
        let sep = separator(b);
        let (mut y, mut m, mut d, _) = date_part(b, sep)?;
        let (mut hh, mut mm, mut ss, mut us, mut off) = (0, 0, 0, 0, None);
        if b.len() > sep {
            let start = sep + s[sep..].chars().next().map_or(1, char::len_utf8);
            let end = b.len();
            let tz = (start..end).find(|&i| matches!(b[i], b'Z' | b'+' | b'-')).unwrap_or(end);
            let (v, trailing) = hms(b, start, tz)?;
            [hh, mm, ss, us] = v;
            if tz == end {
                if trailing {
                    return None;
                }
            } else if b[tz] == b'Z' {
                if b.get(tz + 1).is_some_and(|c| *c != 0) {
                    return None;
                }
                off = Some(0);
            } else {
                let sign = if b[tz] == b'-' { -1 } else { 1 };
                let (t, trailing) = hms(b, tz + 1, end)?;
                let total = ((t[0] * 60 + t[1]) * 60 + t[2]) * 1_000_000 + t[3];
                if trailing || total >= DAY_US {
                    return None;
                }
                off = Some(sign * total);
            }
            if hh == 24 {
                if mm != 0 || ss != 0 || us != 0 {
                    return None;
                }
                hh = 0;
                if (1..=12).contains(&m) && d <= crate::engine::dim(y as i32, m as u32) as i64 {
                    d += 1;
                    if d > crate::engine::dim(y as i32, m as u32) as i64 {
                        d = 1;
                        m += 1;
                        if m > 12 {
                            m = 1;
                            y += 1;
                        }
                    }
                }
            }
        }
        if !(1..=12).contains(&m) || !(1..=9999).contains(&y) || d < 1 || d > crate::engine::dim(y as i32, m as u32) as i64 {
            return None;
        }
        if hh > 23 || mm > 59 || ss > 59 {
            return None;
        }
        let day = Day::from_ymd(y as i32, m as u32, d as u32).ok()?;
        Some(Dt { ord: day.ordinal() as i64, us: ((hh * 60 + mm) * 60 + ss) * 1_000_000 + us, off })
    }

    pub fn now_utc() -> Dt {
        let t = SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_micros() as i64).unwrap_or(0);
        Dt { ord: EPOCH_ORD + t.div_euclid(DAY_US), us: t.rem_euclid(DAY_US), off: Some(0) }
    }

    pub fn instant(&self) -> i64 {
        self.ord * DAY_US + self.us - self.off.unwrap_or(0)
    }

    pub fn with_utc(self) -> Dt {
        Dt { off: self.off.or(Some(0)), ..self }
    }

    pub fn drop_micros(self) -> Dt {
        Dt { us: self.us - self.us % 1_000_000, ..self }
    }

    pub fn minus(&self, o: &Dt) -> Option<i64> {
        match (self.off, o.off) {
            (Some(_), Some(_)) => Some(self.instant() - o.instant()),
            (None, None) => Some((self.ord * DAY_US + self.us) - (o.ord * DAY_US + o.us)),
            _ => None,
        }
    }

    pub fn plus(self, us: i64) -> Option<Dt> {
        let t = self.ord * DAY_US + self.us + us;
        let ord = t.div_euclid(DAY_US);
        Day::from_ordinal(ord as i32).ok()?;
        Some(Dt { ord, us: t.rem_euclid(DAY_US), ..self })
    }

    pub fn isoformat(&self) -> String {
        let (y, m, d) = Day::from_ordinal(self.ord as i32).map(|x| x.ymd()).unwrap_or((1, 1, 1));
        let s = self.us / 1_000_000;
        let mut out = format!("{y:04}-{m:02}-{d:02}T{:02}:{:02}:{:02}", s / 3600, s / 60 % 60, s % 60);
        if self.us % 1_000_000 != 0 {
            out.push_str(&format!(".{:06}", self.us % 1_000_000));
        }
        if let Some(off) = self.off {
            let (sign, a) = if off < 0 { ('-', -off) } else { ('+', off) };
            let (secs, micro) = (a / 1_000_000, a % 1_000_000);
            out.push_str(&format!("{sign}{:02}:{:02}", secs / 3600, secs / 60 % 60));
            if secs % 60 != 0 || micro != 0 {
                out.push_str(&format!(":{:02}", secs % 60));
                if micro != 0 {
                    out.push_str(&format!(".{micro:06}"));
                }
            }
        }
        out
    }
}

pub fn seconds(us: i64) -> f64 {
    us as f64 / 1e6
}
