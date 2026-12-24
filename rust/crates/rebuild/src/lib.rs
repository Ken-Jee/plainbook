
pub mod bills;
pub mod engine;
pub mod entries;
pub mod folders;
mod hub;
pub use hub::{classified_accounts, currency_exclusions, finished_rows, outside_rows};
pub mod paysuggest;
pub mod planner;
pub mod py;
mod pyclass;
pub mod reconcile;
pub mod statements;
pub mod store;
pub mod taxonomy;
pub mod tx;

use hub_data::HubData;
use money_core::Day;
use rusqlite::Connection;

pub struct Stores<'a> {
    pub money: &'a Connection,
    pub hub: &'a Connection,
}

#[derive(Debug)]
pub enum Error {
    Store(rusqlite::Error),
    Money(money_core::CentsOverflow),
    Py(&'static str),
    Contract(serde_json::Error),
}

impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        Error::Store(e)
    }
}

impl From<money_core::CentsOverflow> for Error {
    fn from(e: money_core::CentsOverflow) -> Self {
        Error::Money(e)
    }
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::Store(e) => write!(f, "store: {e}"),
            Error::Money(e) => write!(f, "{e}"),
            Error::Py(name) => f.write_str(name),
            Error::Contract(e) => write!(f, "hub-data contract: {e}"),
        }
    }
}

impl std::error::Error for Error {}

pub use hub::bank_view;
pub use hub::project_bills;

pub fn rebuild(stores: &Stores, as_of: Day) -> Result<HubData, Error> {
    serde_json::from_value(rebuild_value(stores, as_of, true)?).map_err(Error::Contract)
}

pub fn rebuild_value(stores: &Stores, as_of: Day, stamp: bool) -> Result<serde_json::Value, Error> {
    hub::data(stores, as_of, stamp, false)
}

/// The same data for the running app, which keeps it in memory. `folders.row_index` gives each row's place
/// in `txns` instead of `folders.rows` with a second copy (read one with `folders::row`).
pub fn rebuild_shared(stores: &Stores, as_of: Day, stamp: bool) -> Result<serde_json::Value, Error> {
    hub::data(stores, as_of, stamp, true)
}
