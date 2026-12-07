use serde_json::{Map, Value};

pub type Obj = Map<String, Value>;

pub static NULL: Value = Value::Null;

pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().is_some_and(|f| f != 0.0),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

pub trait Get {
    fn at(&self, k: &str) -> &Value;
    fn is(&self, k: &str) -> bool {
        truthy(self.at(k))
    }
    fn str_or<'a>(&'a self, k: &str, d: &'a str) -> &'a str {
        self.at(k).as_str().unwrap_or(d)
    }
    fn s(&self, k: &str) -> &str {
        self.at(k).as_str().unwrap_or("")
    }
    fn opt_s(&self, k: &str) -> Option<&str> {
        self.at(k).as_str()
    }
    fn text(&self, k: &str) -> &str {
        self.at(k).as_str().unwrap_or("")
    }
    fn i(&self, k: &str) -> i64 {
        int(self.at(k))
    }
    fn opt_i(&self, k: &str) -> Option<i64> {
        let v = self.at(k);
        if v.is_null() { None } else { Some(int(v)) }
    }
}

impl Get for Value {
    fn at(&self, k: &str) -> &Value {
        self.get(k).unwrap_or(&NULL)
    }
}

impl Get for Obj {
    fn at(&self, k: &str) -> &Value {
        self.get(k).unwrap_or(&NULL)
    }
}

pub fn int(v: &Value) -> i64 {
    match v {
        Value::Number(n) => n.as_i64().unwrap_or_else(|| n.as_f64().map(|f| f as i64).unwrap_or(0)),
        Value::Bool(b) => *b as i64,
        _ => 0,
    }
}

pub fn or<'a>(v: &'a Value, d: &'a Value) -> &'a Value {
    if truthy(v) { v } else { d }
}

pub fn opt_str(v: Option<&str>) -> Value {
    v.map_or(Value::Null, |s| Value::String(s.to_string()))
}

pub fn tags(raw: &Value) -> Value {
    Value::Array(raw.as_str().unwrap_or("").split(',').filter(|t| !t.is_empty()).map(Value::from).collect())
}

pub fn len(s: &str) -> usize {
    s.chars().count()
}

pub fn round_half_even(x: f64) -> i64 {
    x.round_ties_even() as i64
}

pub fn round1(x: f64) -> f64 {
    round_to(x, 1)
}

pub fn round_to(x: f64, nd: usize) -> f64 {
    let s = format!("{:.*}", nd, x);
    s.parse().unwrap_or(x)
}

pub fn cmp(a: &Value, b: &Value) -> std::cmp::Ordering {
    match (a, b) {
        (Value::Number(x), Value::Number(y)) => x.as_f64().unwrap_or(0.0).total_cmp(&y.as_f64().unwrap_or(0.0)),
        (Value::Bool(x), Value::Bool(y)) => x.cmp(y),
        (Value::String(x), Value::String(y)) => x.cmp(y),
        _ => std::cmp::Ordering::Equal,
    }
}

pub fn fstr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(b) => if *b { "True" } else { "False" }.into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.as_i64().map(|i| i.to_string()).unwrap_or_else(|| crate::json::repr(n.as_f64().unwrap_or(0.0))),
        other => other.to_string(),
    }
}
