
#[cfg(feature = "db")]
pub mod categorize;
mod dec;
pub mod decode;
mod difflib;
#[cfg(feature = "db")]
pub mod feedback;
pub mod grammar;
#[cfg(feature = "db")]
pub mod identity;
#[cfg(feature = "db")]
pub mod matching;
pub mod parse;
mod py;
mod pytables;
#[cfg(feature = "db")]
pub mod pyv;
#[cfg(feature = "db")]
pub mod routes;
mod seam;
pub mod solve;
#[cfg(feature = "db")]
pub mod tax;
mod taxrate;

pub use dec::Dec;
pub use py::Err;

use serde_json::Value;

pub fn parse(engine: &str, lines: &[String], template: Option<&str>, grammar_v2: bool) -> Value {
    json::reading(&if grammar_v2 {
        grammar::parse_v2(engine, lines, template)
    } else {
        parse::parse(engine, lines, template)
    })
}

pub fn fuzzy_has(s: &str, word: &str, cutoff: f64) -> bool {
    parse::fuzzy_has(s, word, cutoff)
}

pub mod json;
pub mod pure;
