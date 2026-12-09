use serde_json::Value;
use std::fmt::Write;

/// The largest small state file (`link/`, `helper.json`) read, in bytes.
pub const MAX_STATE_FILE: u64 = 64 * 1024;

/// Reads a small JSON object written by another process: a regular file (links refused, a FIFO never
/// waited on) of at most `MAX_STATE_FILE` bytes. Anything else reads as missing.
pub fn read_state(path: &std::path::Path) -> Option<Value> {
    use std::io::Read;
    use std::os::unix::fs::OpenOptionsExt;
    let file = std::fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
        .ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let mut raw = Vec::new();
    file.take(MAX_STATE_FILE + 1).read_to_end(&mut raw).ok()?;
    if raw.len() as u64 > MAX_STATE_FILE {
        return None;
    }
    serde_json::from_slice::<Value>(&raw).ok().filter(Value::is_object)
}

pub fn dumps(v: &Value) -> Vec<u8> {
    let mut out = String::with_capacity(4096);
    write(&mut out, v, (",", ":"));
    out.into_bytes()
}

pub fn dumps_spaced(v: &Value) -> String {
    let mut out = String::new();
    write(&mut out, v, (", ", ": "));
    out
}

fn write(out: &mut String, v: &Value, sep: (&str, &str)) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                let _ = write!(out, "{i}");
            } else if let Some(u) = n.as_u64() {
                let _ = write!(out, "{u}");
            } else {
                float_repr(out, n.as_f64().unwrap_or(f64::NAN));
            }
        }
        Value::String(s) => string(out, s),
        Value::Array(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push_str(sep.0);
                }
                write(out, x, sep);
            }
            out.push(']');
        }
        Value::Object(o) => {
            out.push('{');
            for (i, (k, x)) in o.iter().enumerate() {
                if i > 0 {
                    out.push_str(sep.0);
                }
                string(out, k);
                out.push_str(sep.1);
                write(out, x, sep);
            }
            out.push('}');
        }
    }
}

fn string(out: &mut String, s: &str) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            ' '..='~' => out.push(c),
            _ => {
                let mut buf = [0u16; 2];
                for u in c.encode_utf16(&mut buf) {
                    let _ = write!(out, "\\u{:04x}", u);
                }
            }
        }
    }
    out.push('"');
}

pub fn float_repr(out: &mut String, f: f64) {
    if f.is_nan() {
        out.push_str("NaN");
        return;
    }
    if f.is_infinite() {
        out.push_str(if f > 0.0 { "Infinity" } else { "-Infinity" });
        return;
    }
    let sci = format!("{:e}", f);
    let (mant, exp) = sci.split_once('e').unwrap_or((&sci, "0"));
    let exp: i32 = exp.parse().unwrap_or(0);
    let (neg, mant) = mant.strip_prefix('-').map_or((false, mant), |m| (true, m));
    let digits: String = mant.chars().filter(|c| *c != '.').collect();
    if neg {
        out.push('-');
    }
    if (-4..16).contains(&exp) {
        if exp < 0 {
            out.push_str("0.");
            for _ in 0..(-exp - 1) {
                out.push('0');
            }
            out.push_str(&digits);
        } else {
            let point = exp as usize + 1;
            if digits.len() <= point {
                out.push_str(&digits);
                for _ in digits.len()..point {
                    out.push('0');
                }
                out.push_str(".0");
            } else {
                out.push_str(&digits[..point]);
                out.push('.');
                out.push_str(&digits[point..]);
            }
        }
    } else {
        out.push_str(&digits[..1]);
        if digits.len() > 1 {
            out.push('.');
            out.push_str(&digits[1..]);
        }
        let _ = write!(out, "e{}{:02}", if exp < 0 { '-' } else { '+' }, exp.abs());
    }
}

pub fn repr(f: f64) -> String {
    let mut s = String::new();
    float_repr(&mut s, f);
    s
}

#[cfg(test)]
mod tests {
    #[test]
    fn writes_what_python_json_dumps_writes() {
        let want = r#"{"f":[0.1,1.0,-0.0,123456789012345.6,1e+16,1.5e+16,1e-05,0.0001,2.5e-07,1e+22,33.3,5e-324,1.7976931348623157e+308,-12.5],"s":["\u00e9","\u2028","\ud83d\ude00","\u007f","\u0001","a\"b\\c\n\t"],"i":[0,-7,9007199254740993]}"#;
        let v: serde_json::Value = serde_json::from_str(want).unwrap();
        assert_eq!(String::from_utf8(super::dumps(&v)).unwrap(), want);
    }
}
