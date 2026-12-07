use money_core::Cents;

use crate::py::Err;

#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct Dec {
    int: String,
    exp: i64,
}

impl Dec {
    pub fn parse(s: &str) -> Option<Dec> {
        let (whole, frac) = s.split_once('.').unwrap_or((s, ""));
        let digits = format!("{whole}{frac}");
        if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
            return None;
        }
        let int = digits.trim_start_matches('0');
        Some(Dec {
            int: if int.is_empty() {
                "0".into()
            } else {
                int.into()
            },
            exp: -(frac.len() as i64),
        })
    }

    pub fn to_str(&self) -> String {
        let n = self.int.len() as i64;
        let left = self.exp + n;
        let dot = if self.exp <= 0 && left > -6 { left } else { 1 };
        let (ip, fp) = if dot <= 0 {
            (
                "0".to_string(),
                format!(".{}{}", "0".repeat((-dot) as usize), self.int),
            )
        } else if dot >= n {
            (
                format!("{}{}", self.int, "0".repeat((dot - n) as usize)),
                String::new(),
            )
        } else {
            (
                self.int[..dot as usize].to_string(),
                format!(".{}", &self.int[dot as usize..]),
            )
        };
        let e = if left == dot {
            String::new()
        } else {
            format!("E{:+}", left - dot)
        };
        format!("{ip}{fp}{e}")
    }

    pub fn times_cents(&self, u: Cents) -> Result<Cents, Err> {
        let c: u128 = self.int.parse().map_err(|_| Err::InvalidOperation)?;
        let p = c
            .checked_mul(u.0.unsigned_abs() as u128)
            .ok_or(Err::InvalidOperation)?;
        if p.to_string().len() > 28 || self.exp > 0 {
            return Err(Err::InvalidOperation);
        }
        let scale = 10u128
            .checked_pow((-self.exp) as u32)
            .ok_or(Err::InvalidOperation)?;
        let q = p / scale + u128::from(p % scale * 2 >= scale);
        let q = i64::try_from(q).map_err(|_| Err::InvalidOperation)?;
        Ok(Cents(if u.0 < 0 { -q } else { q }))
    }
}
