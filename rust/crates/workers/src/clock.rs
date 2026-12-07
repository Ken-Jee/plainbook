
use money_core::Day;

pub const EPOCH_ORD: i64 = 719_163;
const DAY_US: i64 = 86_400_000_000;

pub fn unix_us(d: &views::dt::Dt) -> i64 {
    d.instant() - EPOCH_ORD * DAY_US
}

#[derive(Debug, Clone, Copy)]
pub struct Now {
    pub unix_us: i64,
    pub off: i64,
}

fn offset_at(unix: i64) -> i64 {
    unsafe {
        let mut tm: libc::tm = std::mem::zeroed();
        let t: libc::time_t = unix;
        libc::localtime_r(&t, &mut tm);
        tm.tm_gmtoff
    }
}

impl Now {
    pub fn system() -> Now {
        let us = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_micros() as i64);
        Now { unix_us: us, off: offset_at(us.div_euclid(1_000_000)) }
    }

    pub fn local(day: Day, h: u32, m: u32, s: u32) -> Now {
        let (y, mo, d) = day.ymd();
        let unix = unsafe {
            let mut tm: libc::tm = std::mem::zeroed();
            tm.tm_year = y - 1900;
            tm.tm_mon = mo as i32 - 1;
            tm.tm_mday = d as i32;
            tm.tm_hour = h as i32;
            tm.tm_min = m as i32;
            tm.tm_sec = s as i32;
            tm.tm_isdst = -1;
            libc::mktime(&mut tm)
        };
        Now { unix_us: unix * 1_000_000, off: offset_at(unix) }
    }

    pub fn from_env() -> Result<Now, String> {
        let Ok(s) = std::env::var("MONEYHUB_NOW") else { return Ok(Now::system()) };
        let bad = || format!("bad MONEYHUB_NOW: {s}");
        let day = Day::parse_iso(s.get(..10).ok_or_else(bad)?).map_err(|_| bad())?;
        let t: Vec<u32> = s.get(11..).ok_or_else(bad)?.split(':').map(|x| x.parse().map_err(|_| bad())).collect::<Result<_, _>>()?;
        Ok(Now::local(day, t[0], *t.get(1).unwrap_or(&0), *t.get(2).unwrap_or(&0)))
    }

    pub fn secs(&self) -> i64 {
        self.unix_us.div_euclid(1_000_000)
    }

    fn local_secs(&self) -> i64 {
        self.secs() + self.off
    }

    pub fn date(&self) -> Day {
        Day::from_ordinal((EPOCH_ORD + self.local_secs().div_euclid(86_400)) as i32).expect("a clock date")
    }

    pub fn hour(&self) -> u32 {
        (self.local_secs().rem_euclid(86_400) / 3600) as u32
    }

    pub fn weekday(&self) -> u32 {
        self.date().weekday()
    }

    pub fn at(&self, hour: u32) -> i64 {
        (self.date().ordinal() as i64 - EPOCH_ORD) * 86_400 + hour as i64 * 3600 - self.off
    }

    pub fn utc(&self) -> String {
        crate::app::utc_iso(self.secs())
    }

    pub fn naive(&self) -> views::dt::Dt {
        let local = self.unix_us + self.off * 1_000_000;
        views::dt::Dt { ord: EPOCH_ORD + local.div_euclid(DAY_US), us: local.rem_euclid(DAY_US), off: None }
    }
}
