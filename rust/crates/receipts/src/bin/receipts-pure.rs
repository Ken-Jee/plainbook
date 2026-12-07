use std::io::{BufRead, BufWriter, Write};

use receipts::{Err, pure};
use serde_json::{Value, json};

fn main() {
    let stdin = std::io::stdin();
    let mut out = BufWriter::new(std::io::stdout());
    for line in stdin.lock().lines() {
        let req: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let name = req["fn"].as_str().unwrap();
        let ans = match pure::call(name, req["args"].as_array().unwrap()) {
            Ok(v) => json!({ "ok": v }),
            Err(e) => json!({ "err": Err::name(e) }),
        };
        writeln!(out, "{ans}").unwrap();
        if req.get("flush").is_some_and(|f| f.as_bool() == Some(true)) {
            out.flush().unwrap();
        }
    }
    out.flush().unwrap();
}
