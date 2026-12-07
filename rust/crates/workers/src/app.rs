
pub use hub_store::config::{Config as Cfg, check_private_dir, home};
pub use hub_store::hubdb::{get_setting, now, set_setting};
pub use hub_store::source::connect_ro as open_ro;

use rusqlite::Connection;
use std::path::Path;

pub fn open_app(path: &Path) -> Result<Connection, String> {
    hub_store::hubdb::open(path, false)
}

pub fn utc_iso(unix: i64) -> String {
    let day = money_core::Day::from_ordinal((crate::clock::EPOCH_ORD + unix.div_euclid(86_400)) as i32).expect("a clock date");
    let s = unix.rem_euclid(86_400);
    format!("{}T{:02}:{:02}:{:02}+00:00", day.iso(), s / 3600, s / 60 % 60, s % 60)
}
