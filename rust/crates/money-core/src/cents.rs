use serde::{Deserialize, Serialize};
use std::fmt;
use std::iter::Sum;
use std::ops::{Add, AddAssign, Neg, Sub, SubAssign};

#[derive(Copy, Clone, Debug, Default, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(transparent)]
pub struct Cents(pub i64);

#[derive(Copy, Clone, Debug, PartialEq, Eq)]
pub struct CentsOverflow;

impl fmt::Display for CentsOverflow {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("cents overflow")
    }
}

impl std::error::Error for CentsOverflow {}

impl Cents {
    pub const ZERO: Cents = Cents(0);

    pub fn checked_add(self, o: Cents) -> Result<Cents, CentsOverflow> {
        self.0.checked_add(o.0).map(Cents).ok_or(CentsOverflow)
    }

    pub fn checked_sub(self, o: Cents) -> Result<Cents, CentsOverflow> {
        self.0.checked_sub(o.0).map(Cents).ok_or(CentsOverflow)
    }

    pub fn checked_neg(self) -> Result<Cents, CentsOverflow> {
        self.0.checked_neg().map(Cents).ok_or(CentsOverflow)
    }

    pub fn checked_mul(self, n: i64) -> Result<Cents, CentsOverflow> {
        self.0.checked_mul(n).map(Cents).ok_or(CentsOverflow)
    }

    pub fn checked_abs(self) -> Result<Cents, CentsOverflow> {
        self.0.checked_abs().map(Cents).ok_or(CentsOverflow)
    }

    pub fn div_floor(self, n: i64) -> Result<(i64, i64), CentsOverflow> {
        if n == 0 {
            return Err(CentsOverflow);
        }
        let q = self.0.checked_div(n).ok_or(CentsOverflow)?;
        let r = self.0 - q * n;
        Ok(if r != 0 && ((r < 0) != (n < 0)) { (q - 1, r + n) } else { (q, r) })
    }

    pub fn try_sum<I: IntoIterator<Item = Cents>>(it: I) -> Result<Cents, CentsOverflow> {
        it.into_iter().try_fold(Cents::ZERO, Cents::checked_add)
    }

    pub fn parts(self) -> (bool, u64, u8) {
        let a = self.0.unsigned_abs();
        (self.0 < 0, a / 100, (a % 100) as u8)
    }
}

impl Add for Cents {
    type Output = Cents;
    fn add(self, o: Cents) -> Cents {
        self.checked_add(o).expect("cents overflow")
    }
}

impl Sub for Cents {
    type Output = Cents;
    fn sub(self, o: Cents) -> Cents {
        self.checked_sub(o).expect("cents overflow")
    }
}

impl Neg for Cents {
    type Output = Cents;
    fn neg(self) -> Cents {
        self.checked_neg().expect("cents overflow")
    }
}

impl AddAssign for Cents {
    fn add_assign(&mut self, o: Cents) {
        *self = *self + o;
    }
}

impl SubAssign for Cents {
    fn sub_assign(&mut self, o: Cents) {
        *self = *self - o;
    }
}

impl Sum for Cents {
    fn sum<I: Iterator<Item = Cents>>(it: I) -> Cents {
        Cents::try_sum(it).expect("cents overflow")
    }
}

#[cfg(kani)]
mod proofs {
    use super::*;

    #[kani::proof]
    fn add_never_wraps() {
        let (a, b): (i64, i64) = (kani::any(), kani::any());
        match Cents(a).checked_add(Cents(b)) {
            Ok(c) => assert!(c.0 as i128 == a as i128 + b as i128),
            Err(_) => assert!((a as i128 + b as i128) > i64::MAX as i128 || (a as i128 + b as i128) < i64::MIN as i128),
        }
    }

    #[kani::proof]
    fn div_floor_matches_python() {
        let (a, n): (i64, i64) = (kani::any(), kani::any());
        kani::assume(n != 0 && !(a == i64::MIN && n == -1));
        let (q, r) = Cents(a).div_floor(n).unwrap();
        assert!(q * n + r == a);
        assert!(if n > 0 { 0 <= r && r < n } else { n < r && r <= 0 });
    }

    #[kani::proof]
    fn parts_round_trip() {
        let a: i64 = kani::any();
        kani::assume(a != i64::MIN);
        let (neg, whole, frac) = Cents(a).parts();
        let back = whole as i128 * 100 + frac as i128;
        assert!(if neg { -back == a as i128 } else { back == a as i128 });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn rng(seed: &mut u64) -> i64 {
        *seed ^= *seed << 13;
        *seed ^= *seed >> 7;
        *seed ^= *seed << 17;
        *seed as i64
    }

    #[test]
    fn checked_ops_agree_with_i128() {
        let mut s = 0x9e3779b97f4a7c15u64;
        for i in 0..200_000 {
            let (a, b) = (rng(&mut s) >> (i % 64), rng(&mut s) >> (i % 50));
            let wide = a as i128 + b as i128;
            let fits = wide >= i64::MIN as i128 && wide <= i64::MAX as i128;
            assert_eq!(Cents(a).checked_add(Cents(b)).ok().map(|c| c.0 as i128), fits.then_some(wide));
            if b != 0 && !(a == i64::MIN && b == -1) {
                let (wa, wb) = (a as i128, b as i128);
                let r = ((wa % wb) + wb) % wb;
                assert_eq!(Cents(a).div_floor(b).unwrap(), (((wa - r) / wb) as i64, r as i64));
            }
        }
    }

    #[test]
    fn sum_refuses_overflow() {
        assert_eq!(Cents::try_sum([Cents(i64::MAX), Cents(1)]), Err(CentsOverflow));
        assert_eq!(Cents::try_sum([Cents(-5), Cents(7), Cents(-2)]), Ok(Cents::ZERO));
    }

    #[test]
    fn serializes_as_bare_integer() {
        assert_eq!(serde_json::to_string(&Cents(-1234)).unwrap(), "-1234");
        assert_eq!(serde_json::from_str::<Cents>("120000").unwrap(), Cents(120000));
        assert!(serde_json::from_str::<Cents>("12.5").is_err());
    }
}
