use super::{
    catalog::{self, Result, error},
    pdf,
};
use crate::{plugins::Host, sources};
use regex::Regex;
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::Path,
};
use views::py::Get;
fn fail(message: impl Into<String>) -> catalog::Error {
    error("ParserError", message)
}
#[derive(Default)]
pub struct Options {
    pub account: Option<String>,
    pub institution: Option<String>,
    pub currency: Option<String>,
    pub preset: Option<String>,
    pub grammar: Option<String>,
}
impl Options {
    pub fn account(&self) -> &str {
        self.account
            .as_deref()
            .filter(|s| !s.is_empty())
            .unwrap_or("imported")
    }
    pub fn currency(&self) -> &str {
        self.currency
            .as_deref()
            .filter(|s| !s.is_empty())
            .unwrap_or("USD")
    }
}
pub const ORDERS: [(&str, &str, [&str; 11]); 4] = [
    (
        "amazon_orders",
        "amazon",
        [
            "Order ID",
            "Order Date",
            "Merchant",
            "Item Title",
            "Quantity",
            "Unit Price",
            "Item Total",
            "Order Total",
            "Tax",
            "Shipping",
            "Currency",
        ],
    ),
    (
        "apple_orders",
        "apple",
        [
            "Order Number",
            "Purchase Date",
            "Vendor",
            "Item",
            "Qty",
            "Unit Price",
            "Line Total",
            "Order Total",
            "Tax",
            "Shipping Fee",
            "Currency",
        ],
    ),
    (
        "ebay_orders",
        "ebay",
        [
            "Order ID",
            "Purchase Date",
            "Seller",
            "Item Title",
            "Quantity",
            "Item Price",
            "Item Total",
            "Order Total",
            "Sales Tax",
            "Shipping Cost",
            "Currency",
        ],
    ),
    (
        "walmart_orders",
        "walmart",
        [
            "Order Number",
            "Order Date",
            "Seller",
            "Product Name",
            "Quantity",
            "Unit Price",
            "Line Total",
            "Order Total",
            "Tax",
            "Shipping",
            "Currency",
        ],
    ),
];
fn headers(bytes: &[u8]) -> Option<Vec<String>> {
    let bytes = &bytes[..bytes.len().min(65536)];
    let first = bytes.split(|&b| b == b'\n' || b == b'\r').next()?;
    let text = std::str::from_utf8(first)
        .ok()?
        .trim_start_matches('\u{feff}');
    csv::ReaderBuilder::new()
        .has_headers(false)
        .from_reader(text.as_bytes())
        .records()
        .next()?
        .ok()
        .map(|r| r.iter().map(str::to_string).collect())
}
fn canonical(headers: &[String]) -> bool {
    let found = headers
        .iter()
        .filter(|s| !s.trim().is_empty())
        .map(|s| s.trim().to_lowercase())
        .collect::<BTreeSet<_>>();
    found == BTreeSet::from(["date".into(), "description".into(), "amount".into()])
        || found
            == BTreeSet::from([
                "date".into(),
                "description".into(),
                "amount".into(),
                "reference".into(),
            ])
}
fn detected_preset(headers: &[String]) -> Option<String> {
    let presets: Value = serde_json::from_str(include_str!("../presets.json")).unwrap();
    let found = headers
        .iter()
        .map(|s| s.trim().to_lowercase())
        .collect::<Vec<_>>();
    presets
        .as_array()?
        .iter()
        .find(|p| {
            p.at("layouts").as_array().is_some_and(|ls| {
                ls.iter().any(|l| {
                    l.at("headers").as_array().is_some_and(|h| {
                        h.iter()
                            .filter_map(Value::as_str)
                            .map(|s| s.trim().to_lowercase())
                            .collect::<Vec<_>>()
                            == found
                    })
                })
            })
        })
        .map(|p| p.s("name").to_string())
}
fn ext(path: &Path) -> String {
    path.extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_lowercase()
}
pub fn file_text(path: &Path, bytes: &[u8]) -> Result<String> {
    match ext(path).as_str() {
        "txt" => Ok(sources::decode(
            &bytes[..bytes.len().min(2 * 1024 * 1024)],
            "txt",
        )),
        "pdf" => Ok(pdf::text(bytes, 500)?.join("\n")),
        _ => Err(fail("unsupported text document")),
    }
}
pub fn looks_receipt(text: &str) -> bool {
    let lines = text.lines().map(receipts::parse::norm).collect::<Vec<_>>();
    let joined = lines.join("\n");
    if !Regex::new(r"\b(?:TOTAL|AMOUNT DUE|BALANCE DUE)\b")
        .unwrap()
        .is_match(&joined)
    {
        return false;
    }
    joined.contains("SUBTOTAL")
        || lines
            .iter()
            .filter(|s| {
                Regex::new(r"[A-Z]{3}").unwrap().is_match(s)
                    && receipts::parse::lp(s, false).0.is_some()
            })
            .count()
            >= 2
}
fn iso(text: &str) -> Option<String> {
    if text.contains('-') {
        return money_core::Day::parse_iso(text).ok().map(|d| d.iso());
    }
    let p = text.split('/').collect::<Vec<_>>();
    if p.len() != 3 {
        return None;
    }
    let year = if p[2].len() == 2 {
        format!("20{}", p[2])
    } else {
        p[2].into()
    };
    let month = p[0].parse::<u8>().ok()?;
    let day = p[1].parse::<u8>().ok()?;
    money_core::Day::parse_iso(&format!("{year}-{month:02}-{day:02}"))
        .ok()
        .map(|d| d.iso())
}
fn clean(text: &str) -> String {
    text.split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .trim_matches([' ', '\t', ':', ';', ',', '.'])
        .to_string()
}
pub fn bill(text: &str) -> Option<Value> {
    let date = r"([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}|[0-9]{4}-[0-9]{2}-[0-9]{2})";
    let amount=Regex::new(r"(?i)(?:TOTAL\s+)?(?:AMOUNT|BALANCE)\s+DUE(?:\s+THIS\s+PERIOD)?\s*:?\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]{2})?)|\bTOTAL\s+DUE\s*:?\s*\$?\s*([0-9][0-9,]*(?:\.[0-9]{2})?)").unwrap();
    let due = Regex::new(&format!(r"(?i)\bDUE\s+(?:DATE|BY)\s*[:\-]?\s*{date}")).unwrap();
    let period = Regex::new(&format!(
        r"(?i)\b(?:STATEMENT\s+|BILLING\s+)?PERIOD\s*:?\s*{date}\s*(?:-|to|through)\s*{date}"
    ))
    .unwrap();
    let biller = Regex::new(r"(?i)^\s*(?:BILLER|BILL\s+FROM|FROM)\s*:\s*(.+?)\s*$").unwrap();
    let lines = text
        .lines()
        .filter(|s| !s.trim().is_empty())
        .collect::<Vec<_>>();
    let cents = lines
        .iter()
        .filter(|s| !s.to_uppercase().contains("MINIMUM"))
        .find_map(|s| {
            let c = amount.captures(s)?;
            let n = c.get(1).or_else(|| c.get(2))?.as_str().replace(',', "");
            let (whole, frac) = n.split_once('.').unwrap_or((&n, ""));
            whole
                .parse::<i64>()
                .ok()?
                .checked_mul(100)?
                .checked_add(format!("{frac}00")[..2].parse().ok()?)
        })?;
    let due_date = lines
        .iter()
        .find_map(|s| iso(due.captures(s)?.get(1)?.as_str()));
    let (start, end) = lines
        .iter()
        .find_map(|s| {
            let c = period.captures(s)?;
            Some((iso(&c[1]), iso(&c[2])))
        })
        .unwrap_or_default();
    let name = lines
        .iter()
        .find_map(|s| {
            biller
                .captures(s)
                .map(|c| clean(&c[1]))
                .filter(|s| !s.is_empty())
        })
        .or_else(|| lines.iter().map(|s| clean(s)).find(|s| !s.is_empty()))
        .map(|s| s.chars().take(120).collect::<String>());
    Some(
        json!({"biller":name,"amount_due_cents":cents,"due_date":due_date,"period_start":start,"period_end":end}),
    )
}
fn bill_choice(text: &str, host: &mut Host) -> Option<(String, f64)> {
    let mut best = bill(text).map(|b| {
        (
            "generic".into(),
            if b.at("due_date").is_null() {
                0.6
            } else {
                0.82
            },
        )
    });
    let names = host
        .metadata
        .at("bill_template_meta")
        .as_array()
        .cloned()
        .unwrap_or_default();
    for p in names {
        if p.s("name") == "generic" {
            continue;
        }
        let name = p.s("name");
        let score = host
            .call(&json!({"operation":"bill_detect","name":name,"text":text}))
            .ok()
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        if (0.5..=1.0).contains(&score) && best.as_ref().is_none_or(|(_, s)| score > *s) {
            best = Some((name.into(), score));
        }
    }
    best
}
pub fn best(
    path: &Path,
    bytes: &[u8],
    options: &Options,
    host: &mut Host,
    ocr_available: bool,
) -> Option<String> {
    let suffix = ext(path);
    let heads = headers(bytes);
    let raw = String::from_utf8_lossy(&bytes[..bytes.len().min(8192)]).to_uppercase();
    let ofx = raw.contains("<OFX>") || raw.starts_with("OFXHEADER");
    let qfx = suffix == "qfx" || raw.contains("<INTU.BID>");
    let text = file_text(path, bytes).ok();
    let mut candidates = vec![];
    let csv_score = if suffix != "csv" || heads.is_none() {
        0.0
    } else if options.preset.is_some() {
        0.9
    } else if canonical(heads.as_ref().unwrap()) {
        0.92
    } else if detected_preset(heads.as_ref().unwrap()).is_some() {
        0.6
    } else {
        0.2
    };
    candidates.push(("csv_bank".into(), csv_score));
    candidates.push((
        "ofx".into(),
        if ofx && ["ofx", "qfx"].contains(&suffix.as_str()) {
            if qfx { 0.15 } else { 0.9 }
        } else {
            0.0
        },
    ));
    candidates.push((
        "qfx".into(),
        if ofx {
            if qfx { 0.95 } else { 0.1 }
        } else {
            0.0
        },
    ));
    let receipt = match suffix.as_str() {
        "txt" | "pdf" => text.as_ref().map_or(0.0, |t| {
            if looks_receipt(t) {
                0.7
            } else if suffix == "pdf" && t.trim().is_empty() && ocr_available {
                0.55
            } else {
                0.0
            }
        }),
        "png" | "jpg" | "jpeg" | "heic" => {
            if ocr_available {
                0.55
            } else {
                0.0
            }
        }
        _ => 0.0,
    };
    candidates.push(("receipt_text".into(), receipt));
    candidates.push((
        "bill_statement".into(),
        text.as_ref()
            .and_then(|t| bill_choice(t, host))
            .map_or(0.0, |(_, s)| s),
    ));
    for (name, _, layout) in ORDERS {
        candidates.push((
            name.into(),
            if heads
                .as_ref()
                .is_some_and(|h| h.iter().map(String::as_str).eq(layout))
            {
                0.9
            } else {
                0.0
            },
        ));
    }
    let plugins = host
        .metadata
        .at("parser_meta")
        .as_array()
        .cloned()
        .unwrap_or_default();
    for parser in plugins {
        let name = parser.s("name");
        if candidates.iter().any(|(n, _)| n == name) {
            continue;
        }
        let score = host
            .call(&json!({"operation":"parser_detect","name":name,"path":path}))
            .ok()
            .and_then(|v| v.as_f64())
            .unwrap_or(0.0);
        candidates.push((name.into(), score));
    }
    let mut found = None;
    let mut top = 0.0;
    for (name, score) in candidates {
        if (0.5..=1.0).contains(&score) && score > top {
            top = score;
            found = Some(name);
        }
    }
    found
}
pub fn receipt(text: &str, grammar: Option<&str>) -> Result<Value> {
    let lines = text.lines().map(str::to_string).collect::<Vec<_>>();
    let r = if grammar == Some("v2") {
        receipts::grammar::parse_v2("ocr", &lines, None)
    } else {
        receipts::parse::parse("ocr", &lines, None)
    };
    let total = r
        .total
        .ok_or_else(|| fail("receipt_text: no receipt total was found"))?;
    let store = r
        .ident
        .get("name")
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .or_else(|| {
            text.lines()
                .map(receipts::parse::normalize_desc)
                .find(|s| s.chars().count() >= 3 && !s.chars().any(char::is_numeric))
                .map(|s| s.chars().take(80).collect())
        });
    let tax = r
        .taxes
        .iter()
        .filter_map(|(_, (_, a, _))| *a)
        .try_fold(0i64, |sum, c| sum.checked_add(c.0))
        .ok_or_else(|| fail("receipt tax overflow"))?;
    let items=r.items.iter().map(|item|json!({"description":receipts::parse::normalize_desc(&item.desc).chars().take(120).collect::<String>(),"amount_cents":item.price,"discount_cents":item.disc,"quantity":item.qty.map_or(1,|q|q.0)})).collect::<Vec<_>>();
    let date = r.ident.get("dt").map(|s| s.chars().take(10).collect::<String>());
    let mut doc = json!({"store":store,"date":date,"total_cents":total,"tax_cents":tax,"items":items,"untrusted_text":text});
    if r.grammar == "v2" {
        doc["grammar"] = json!("v2");
        doc["pack"] = json!(r.template);
        doc["receipt_discount_cents"] = json!(r.rdisc);
        doc["pack_checks_failed"] = json!(receipts::grammar::pack_checks(&r, &r.template));
    }
    Ok(doc)
}

fn plain_money(raw: &str, field: &str, line: u64) -> Result<i64> {
    let text = raw.trim().replace([',', '$'], "");
    let e = |why: &str| fail(format!("orders: line {line}: {field} {why}"));
    if text.is_empty() {
        return Err(e("is empty"));
    }
    if !{
        static MONEY: std::sync::OnceLock<Regex> = std::sync::OnceLock::new();
        MONEY
            .get_or_init(|| Regex::new(r"^-?[0-9]+(\.[0-9]{1,2})?$").unwrap())
            .is_match(&text)
    } {
        return Err(e("is not a plain amount"));
    }
    let neg = text.starts_with('-');
    let text = text.trim_start_matches('-');
    let (whole, frac) = text.split_once('.').unwrap_or((text, ""));
    let whole = whole.trim_start_matches('0');
    if whole.len() > 17 {
        return Err(e("is too large"));
    }
    let n = whole.parse::<i128>().unwrap_or(0) * 100
        + format!("{frac}00")[..2].parse::<i128>().unwrap();
    if n > i64::MAX as i128 {
        return Err(e("is too large"));
    }
    Ok(if neg { -(n as i64) } else { n as i64 })
}
pub fn orders(bytes: &[u8], source: &str, layout: &[&str; 11], max: u64) -> Result<Value> {
    if bytes.len() as u64 > max {
        return Err(fail(format!(
            "orders: the file is larger than the intake limit of {max} bytes"
        )));
    }
    let text = std::str::from_utf8(bytes)
        .map_err(|_| fail("orders: the file is not UTF-8 text"))?
        .trim_start_matches('\u{feff}');
    let mut reader = csv::ReaderBuilder::new()
        .flexible(true)
        .from_reader(text.as_bytes());
    let head = reader
        .headers()
        .map_err(|e| fail(format!("orders: bad CSV: {e}")))?;
    if !head.iter().eq(layout.iter().copied()) {
        return Err(fail("orders: the CSV headers do not match the layout"));
    }
    let mut out = vec![];
    let mut indices = BTreeMap::<String, usize>::new();
    let mut count = 0;
    let control = Regex::new(r"[\p{Cc}\p{Cf}]").unwrap();
    let date_re = Regex::new(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$").unwrap();
    for row in reader.records() {
        let row = row.map_err(|e| fail(format!("orders: bad CSV: {e}")))?;
        if row.iter().all(|s| s.trim().is_empty()) {
            continue;
        }
        let line = row.position().map_or(2, |p| p.line());
        if row.len() != 11 {
            return Err(fail(format!(
                "orders: row {line} has {} columns; expected 11",
                row.len()
            )));
        }
        if count >= 50000 {
            return Err(fail("orders: more than 50000 rows"));
        }
        count += 1;
        let value = |i: usize, field: &str| -> Result<String> {
            let s = row[i].trim();
            if s.is_empty() {
                Err(fail(format!("orders: line {line}: {field} is empty")))
            } else {
                Ok(s.into())
            }
        };
        let id = value(0, "order id")?;
        let date = row[1].trim();
        if !date_re.is_match(date) {
            return Err(fail(format!("orders: line {line}: date is not YYYY-MM-DD")));
        }
        let date = money_core::Day::parse_iso(date)
            .map_err(|_| fail(format!("orders: line {line}: date is not a real date")))?
            .iso();
        let merchant = value(2, "merchant")?;
        let title = value(3, "item title")?;
        if control.is_match(&title) {
            return Err(fail(format!(
                "orders: line {line}: item title has control characters"
            )));
        }
        let qty = row[4].trim();
        if qty.is_empty() || !qty.bytes().all(|c| c.is_ascii_digit()) {
            return Err(fail(format!(
                "orders: line {line}: quantity is not a whole number"
            )));
        }
        let qty = qty
            .parse::<u64>()
            .ok()
            .filter(|q| qty.len() <= 7 && (1..=1_000_000).contains(q))
            .ok_or_else(|| fail(format!("orders: line {line}: quantity is out of range")))?;
        let mut money = vec![];
        for (i, field) in [
            (5, "unit price"),
            (6, "item total"),
            (7, "order total"),
            (8, "tax"),
            (9, "shipping"),
        ] {
            money.push(plain_money(&row[i], field, line)?);
        }
        if money[2] <= 0 {
            return Err(fail(format!(
                "orders: line {line}: the order total must be greater than zero"
            )));
        }
        let currency = row[10].trim().to_uppercase();
        if currency.len() != 3 || !currency.bytes().all(|c| c.is_ascii_uppercase()) {
            return Err(fail(format!(
                "orders: line {line}: currency is not a three-letter code"
            )));
        }
        let base = json!({"source":source,"order_id":id,"date":date,"merchant":merchant,"items":[],"total_cents":money[2],"tax_cents":money[3],"shipping_cents":money[4],"currency":currency});
        let idx = if let Some(&idx) = indices.get(&id) {
            let prior: &Value = &out[idx];
            if [
                "date",
                "merchant",
                "total_cents",
                "tax_cents",
                "shipping_cents",
                "currency",
            ]
            .iter()
            .any(|k| prior.at(k) != base.at(k))
            {
                return Err(fail(format!(
                    "orders: order {id}: rows disagree on the order totals"
                )));
            }
            idx
        } else {
            let idx = out.len();
            indices.insert(id, idx);
            out.push(base);
            idx
        };
        out[idx]["items"]
            .as_array_mut()
            .unwrap()
            .push(json!({"title":title,"qty":qty,"unit_cents":money[0],"total_cents":money[1]}));
    }
    Ok(
        json!({"rows":out,"schema_version":1,"kind":"order","account":null,"institution":null,"currency":null,"balance":null,"preset":null}),
    )
}
pub fn parse(
    name: &str,
    path: &Path,
    bytes: &[u8],
    options: &Options,
    host: &mut Host,
) -> Result<Value> {
    if let Some((_, source, layout)) = ORDERS.iter().find(|(n, _, _)| *n == name) {
        return orders(bytes, source, layout, 25 * 1024 * 1024);
    }
    if ["csv_bank", "ofx", "qfx"].contains(&name) {
        let (got, used) = if name == "csv_bank" {
            let heads = headers(bytes).unwrap_or_default();
            let used = options.preset.clone().or_else(|| {
                if canonical(&heads) {
                    None
                } else {
                    detected_preset(&heads)
                }
            });
            let mapping = if let Some(name) = &used {
                crate::file_import::preset(name, &heads).map_err(fail)?
            } else {
                if !canonical(&heads) {
                    return Err(fail(
                        "csv_bank: the CSV headers do not match a known layout",
                    ));
                }
                let mut mapping = json!({});
                for h in heads {
                    let key = h.trim().to_lowercase();
                    mapping[if key == "reference" { "id" } else { &key }] = json!(h);
                }
                mapping
            };
            (
                sources::parse_csv(
                    &sources::decode(bytes, "csv"),
                    &mapping,
                    options.account(),
                    options.currency(),
                    json!(options.institution),
                )
                .map_err(|e|error("SourceError",e))?,
                used,
            )
        } else {
            (
                sources::parse_ofx(
                    &sources::decode(bytes, "ofx"),
                    options.account(),
                    options.currency(),
                    json!(options.institution),
                )
                .map_err(fail)?,
                None,
            )
        };
        let account = got
            .at("accounts")
            .as_array()
            .and_then(|a| a.iter().filter_map(Value::as_str).min())
            .unwrap_or(options.account());
        return Ok(
            json!({"rows":got.at("transactions"),"schema_version":1,"kind":"transactions","account":account,"institution":got.at("institution"),"currency":options.currency(),"balance":got.at("balance"),"preset":used}),
        );
    }
    if name == "receipt_text" {
        let backend=super::ocr::Backend::default();
        let text=match ext(path).as_str(){
            "png"|"jpg"|"jpeg"|"heic"=>backend.text(path)?,
            "pdf"=>{let text=file_text(path,bytes)?;if text.trim().is_empty(){backend.text(path)?}else{text}},
            _=>file_text(path,bytes)?,
        };
        return Ok(
            json!({"rows":[receipt(&text,options.grammar.as_deref())?],"schema_version":1,"kind":"receipt"}),
        );
    }
    if name == "bill_statement" {
        let text = file_text(path, bytes)?;
        let (template, _) = bill_choice(&text, host)
            .ok_or_else(|| fail("bill_statement: no bill layout matches this statement"))?;
        let mut doc = if template == "generic" {
            bill(&text).unwrap()
        } else {
            host.call(&json!({"operation":"bill_parse","name":template,"text":text}))
                .map_err(|e| error(e.class, e.message))?
        };
        for key in [
            "biller",
            "amount_due_cents",
            "due_date",
            "period_start",
            "period_end",
        ] {
            if doc.get(key).is_none() {
                doc[key] = Value::Null;
            }
        }
        doc["untrusted_text"] = json!(text);
        return Ok(json!({"rows":[doc],"schema_version":1,"kind":"bill"}));
    }
    host.call(&json!({"operation":"parser_parse","name":name,"path":path}))
        .map_err(|e| error(e.class, e.message))
}
