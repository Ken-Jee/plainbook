use serde::{Deserialize, Deserializer, Serialize, Serializer};
use std::fmt;

#[derive(Copy, Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct Day(i32);

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub enum DayError {
    Value,
    Overflow,
}

impl fmt::Display for DayError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            DayError::Value => "invalid date",
            DayError::Overflow => "date value out of range",
        })
    }
}

impl std::error::Error for DayError {}

const MAX_ORDINAL: i32 = 3_652_059;

pub fn is_leap(y: i32) -> bool {
    y % 4 == 0 && (y % 100 != 0 || y % 400 == 0)
}

pub fn days_in_month(y: i32, m: u32) -> u32 {
    match m {
        2 if is_leap(y) => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        _ => 31,
    }
}

fn days_before_year(y: i32) -> i32 {
    let y = y - 1;
    y * 365 + y / 4 - y / 100 + y / 400
}

fn days_before_month(y: i32, m: u32) -> i32 {
    (1..m).map(|k| days_in_month(y, k) as i32).sum()
}

impl Day {
    pub fn from_ymd(y: i32, m: u32, d: u32) -> Result<Day, DayError> {
        if !(1..=9999).contains(&y) || !(1..=12).contains(&m) || d < 1 || d > days_in_month(y, m) {
            return Err(DayError::Value);
        }
        Ok(Day(days_before_year(y) + days_before_month(y, m) + d as i32))
    }

    pub fn from_ordinal(n: i32) -> Result<Day, DayError> {
        if (1..=MAX_ORDINAL).contains(&n) { Ok(Day(n)) } else { Err(DayError::Value) }
    }

    pub fn ordinal(self) -> i32 {
        self.0
    }

    pub fn ymd(self) -> (i32, u32, u32) {
        let n = self.0 - 1;
        let (n400, n) = (n / 146_097, n % 146_097);
        let (n100, n) = (n / 36_524, n % 36_524);
        let (n4, n) = (n / 1_461, n % 1_461);
        let (n1, n) = (n / 365, n % 365);
        let year = n400 * 400 + n100 * 100 + n4 * 4 + n1 + 1;
        if n1 == 4 || n100 == 4 {
            return (year - 1, 12, 31);
        }
        let mut m = 1;
        let mut left = n;
        while left >= days_in_month(year, m) as i32 {
            left -= days_in_month(year, m) as i32;
            m += 1;
        }
        (year, m, left as u32 + 1)
    }

    pub fn weekday(self) -> u32 {
        ((self.0 + 6) % 7) as u32
    }

    pub fn add_days(self, n: i64) -> Result<Day, DayError> {
        let v = self.0 as i64 + n;
        if (1..=MAX_ORDINAL as i64).contains(&v) { Ok(Day(v as i32)) } else { Err(DayError::Overflow) }
    }

    pub fn days_since(self, o: Day) -> i64 {
        self.0 as i64 - o.0 as i64
    }

    pub fn with_day(self, d: u32) -> Result<Day, DayError> {
        let (y, m, _) = self.ymd();
        Day::from_ymd(y, m, d)
    }

    pub fn iso(self) -> String {
        let (y, m, d) = self.ymd();
        format!("{y:04}-{m:02}-{d:02}")
    }

    pub fn month(self) -> String {
        let (y, m, _) = self.ymd();
        format!("{y:04}-{m:02}")
    }

    pub fn parse_iso(s: &str) -> Result<Day, DayError> {
        let b = s.as_bytes();
        if !s.is_ascii() || !matches!(b.len(), 7 | 8 | 10) {
            return Err(DayError::Value);
        }
        let num = |at: usize, n: usize| -> Result<i32, DayError> {
            let t = b.get(at..at + n).ok_or(DayError::Value)?;
            if !t.iter().all(u8::is_ascii_digit) {
                return Err(DayError::Value);
            }
            Ok(t.iter().fold(0, |a, c| a * 10 + (c - b'0') as i32))
        };
        let year = num(0, 4)?;
        let sep = b[4] == b'-';
        let mut p = 4 + sep as usize;
        if b.get(p) == Some(&b'W') {
            let week = num(p + 1, 2)?;
            p += 3;
            let mut dow = 1;
            if b.len() > p {
                if (b[p] == b'-') != sep {
                    return Err(DayError::Value);
                }
                p += sep as usize;
                dow = num(p, 1)?;
            }
            return Day::from_iso_week(year, week, dow);
        }
        let month = num(p, 2)?;
        p += 2;
        if (b.get(p) == Some(&b'-')) != sep {
            return Err(DayError::Value);
        }
        p += sep as usize;
        Day::from_ymd(year, month as u32, num(p, 2)? as u32)
    }

    pub fn from_iso_week(year: i32, week: i32, dow: i32) -> Result<Day, DayError> {
        if !(1..=9999).contains(&year) || !(1..=7).contains(&dow) {
            return Err(DayError::Value);
        }
        let jan4 = Day::from_ymd(year, 1, 4)?;
        let long = {
            let jan1 = Day::from_ymd(year, 1, 1)?.weekday();
            jan1 == 3 || (jan1 == 2 && is_leap(year))
        };
        if week < 1 || week > 52 + long as i32 {
            return Err(DayError::Value);
        }
        let monday1 = jan4.0 - jan4.weekday() as i32;
        Day::from_ordinal(monday1 + (week - 1) * 7 + dow - 1)
    }
}

impl fmt::Display for Day {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.iso())
    }
}

impl Serialize for Day {
    fn serialize<S: Serializer>(&self, s: S) -> Result<S::Ok, S::Error> {
        s.serialize_str(&self.iso())
    }
}

impl<'de> Deserialize<'de> for Day {
    fn deserialize<D: Deserializer<'de>>(d: D) -> Result<Day, D::Error> {
        let s = String::deserialize(d)?;
        Day::parse_iso(&s).map_err(serde::de::Error::custom)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ordinal_round_trip_over_the_whole_range() {
        for n in (1..=MAX_ORDINAL).step_by(7) {
            let d = Day(n);
            let (y, m, dd) = d.ymd();
            assert_eq!(Day::from_ymd(y, m, dd), Ok(d));
            assert_eq!(Day::parse_iso(&d.iso()), Ok(d));
        }
        assert_eq!(Day::from_ymd(1, 1, 1).unwrap().ordinal(), 1);
        assert_eq!(Day::from_ymd(9999, 12, 31).unwrap().ordinal(), MAX_ORDINAL);
    }
}
