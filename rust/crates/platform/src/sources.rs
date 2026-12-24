use crate::{Result, hash};
use chrono::{Datelike, NaiveDate};
use money_core::{Cents, Day};
use regex::Regex;
use serde_json::{Value, json};
use std::collections::{BTreeSet, HashMap};
use std::io::Read;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use std::sync::LazyLock;
use views::py::{Get, fstr, truthy};

fn text(v: &Value) -> String { if truthy(v) { fstr(v) } else { String::new() } }
pub(crate) fn short(v: &Value, limit: usize) -> Value {
    if v.is_null() { return Value::Null; }
    let s: String = fstr(v).trim().chars().take(limit).collect();
    if s.is_empty() { Value::Null } else { json!(s) }
}

pub fn cents(v: &Value) -> Option<Cents> {
    if v.is_null() { return None; }
    let number = match v {
        Value::Bool(b) => if *b { 1.0 } else { 0.0 },
        Value::Number(n) => n.as_f64()?,
        Value::String(s) => s.trim().chars().map(|c| views::unicode::digit(c).and_then(|d| char::from_digit(d, 10)).unwrap_or(c)).collect::<String>().parse::<f64>().ok()?,
        _ => return None,
    };
    let n = (number * 100.0).round_ties_even();
    if !n.is_finite() || n < i64::MIN as f64 || n >= -(i64::MIN as f64) { return None; }
    Some(Cents(n as i64))
}

pub fn amount(raw: &Value, decimal: &str) -> Option<Cents> {
    let s = text(raw).trim().replace([' ', '$', '£', '€', '¥'], "");
    let negative = s.starts_with('(') && s.ends_with(')');
    let body = s.trim_matches(['(', ')']);
    let unsigned = body.strip_prefix(['-', '+']).unwrap_or(body);
    if unsigned.is_empty() || !unsigned.chars().all(|c| c == ',' || c == '.' || views::unicode::digit(c).is_some()) { return None; }
    let (group, point) = if decimal == "," { ('.', ',') } else { (',', '.') };
    if unsigned.contains(group) {
        if unsigned.find(point).zip(unsigned.find(group)).is_some_and(|(p,g)| p < g) { return None; }
        let whole = unsigned.split(point).next()?;
        let parts: Vec<&str> = whole.split(group).collect();
        if parts[0].is_empty() || parts[0].chars().count() > 3 || !parts[0].chars().all(|c| views::unicode::digit(c).is_some())
            || parts[1..].iter().any(|p| p.chars().count() != 3 || !p.chars().all(|c| views::unicode::digit(c).is_some())) { return None; }
    }
    let normalized = body.replace(group, "").replace(point, ".");
    let n = cents(&json!(normalized))?.0;
    let n = if negative { n.checked_neg()? } else { n };
    if n.unsigned_abs() > rebuild::store::MAX_CENTS as u64 { None } else { Some(Cents(n)) }
}

fn day(raw: &Value, format: &str) -> Option<String> {
    let day = NaiveDate::parse_from_str(text(raw).trim(), format).ok()?;
    // Two-digit years read with a four-digit format land in the first century.
    if !(1900..=9999).contains(&day.year()) { return None; }
    Some(day.format("%Y-%m-%d").to_string())
}

pub fn read_statement(path: &Path) -> Result<Vec<u8>> {
    let file = std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(path)
        .map_err(|e| if e.raw_os_error() == Some(libc::ELOOP) { "file: the import file is a symlink".to_string() } else if e.kind() == std::io::ErrorKind::NotFound { format!("file: the import file {} does not exist", path.display()) } else { "file: the import file cannot be read".into() })?;
    if !file.metadata().map_err(|e| e.to_string())?.is_file() { return Err("file: the import file is not a regular file".into()); }
    let mut data = Vec::new();
    file.take(8 * 1024 * 1024 + 1).read_to_end(&mut data).map_err(|e| e.to_string())?;
    if data.len() > 8 * 1024 * 1024 { return Err("file: the import file is larger than 8 MB".into()); }
    Ok(data)
}

pub fn decode(data: &[u8], format: &str) -> String {
    let head = String::from_utf8_lossy(&data[..data.len().min(4096)]).to_ascii_uppercase();
    let declared = matches!(format,"ofx"|"qfx") && Regex::new(r"(?i)CHARSET\s*:\s*1252").unwrap().is_match(head.split("<OFX>").next().unwrap_or(&head));
    if !declared {
        if let Ok(s) = std::str::from_utf8(data) { return s.trim_start_matches('\u{feff}').to_string(); }
    }
    encoding_rs::WINDOWS_1252.decode(data).0.to_string()
}

fn row(account: &str, item: &str, day: &str, cents: i64, name: Value, currency: &str, id: &str) -> Value {
    json!({"transaction_id": id.chars().take(200).collect::<String>(),"account_id":account,"item_id":item,"date":day,"authorized_date":null,
        "amount_cents":cents,"currency":currency,"name":name,"merchant_name":null,"pending":0,"pending_transaction_id":null,
        "category_primary":null,"category_detailed":null,"payment_channel":null,"logo_url":null,"website":null})
}

fn file_row(account: &str, date: &str, amount: i64, name: Value, currency: &str, id: String, occurrence: usize) -> Value {
    let mut txn = row(account, "", date, amount, name, currency, "");
    txn["transaction_id"] = json!(id);
    if occurrence > 1 {
        txn["occurrence"] = json!(occurrence);
    }
    txn
}

fn currency_code(raw: &str, expected: &str) -> Result<String> {
    let code = raw.trim().to_ascii_uppercase();
    if code.len() != 3 || !code.bytes().all(|c| c.is_ascii_uppercase()) {
        return Err("file: give a three-letter currency code for this statement".into());
    }
    if !expected.is_empty() && !expected.trim().eq_ignore_ascii_case(&code) {
        return Err("file: the currency does not match the statement. Check the currency and try again.".into());
    }
    Ok(code)
}

pub(crate) fn row_hash(account: &str, date: &str, cents: i64, name: &Value) -> String {
    hash(format!("{account}|{date}|{cents}|{}", fstr(name)))[..24].to_string()
}

pub fn parse_csv(input: &str, mapping: &Value, account: &str, currency: &str, institution: Value) -> Result<Value> {
    let positional = mapping.at("positional").as_array();
    let split = truthy(mapping.at("debit")) || truthy(mapping.at("credit"));
    let format = mapping.at("date_format").as_str().filter(|s| !s.is_empty()).unwrap_or("%Y-%m-%d");
    let decimal = mapping.at("decimal").as_str().unwrap_or(".");
    let sign: i64 = if mapping.s("outflow") == "positive" {1} else {-1};
    let mut reader = csv::ReaderBuilder::new().has_headers(positional.is_none()).flexible(true).from_reader(input.as_bytes());
    let heads: Vec<String> = if let Some(p) = positional { p.iter().map(|v| v.as_str().unwrap_or("").to_string()).collect() }
        else { reader.headers().map_err(|_| "file: invalid CSV")?.iter().map(str::to_string).collect() };
    if positional.is_none() {
        let fields: &[&str] = if split { &["date","description","debit","credit"] } else { &["date","amount","description"] };
        for field in fields {
            if !heads.iter().any(|s| s == mapping.s(field)) { return Err(format!("file: the CSV has no {field} column named {}", mapping.at(field).as_str().map_or("None".into(), |s| format!("'{s}'")))); }
        }
    }
    let column = heads.iter().position(|s| s.trim().eq_ignore_ascii_case("currency"));
    let mut currency = if column.is_some() { currency.to_owned() } else {
        currency_code(if currency.is_empty() { "USD" } else { currency }, "")?
    };
    let mut transactions=Vec::new(); let mut accounts=BTreeSet::new(); let mut seen=HashMap::<String,usize>::new(); let mut ordinal=0;
    for record in reader.records() {
        let rec=record.map_err(|_| "file: invalid CSV")?;
        if rec.iter().all(|v| v.trim().is_empty()) { continue; }
        ordinal+=1;
        if ordinal>20000 { return Err("file: the CSV has more than 20000 rows".into()); }
        let fields:HashMap<&str,&str>=heads.iter().zip(rec.iter()).map(|(k,v)|(k.as_str(),v)).collect();
        let val=|field:&str| -> Value { fields.get(mapping.s(field)).map_or(Value::Null,|v|json!(v)) };
        if truthy(mapping.at("pending")) && text(&val("pending")).trim().to_lowercase().starts_with("pending") { continue; }
        if let Some(i) = column {
            currency = currency_code(rec.get(i).unwrap_or(""), &currency)?;
        }
        if currency == "USD" && ["amount", "debit", "credit"].iter().any(|key| {
            fields.get(mapping.s(key)).is_some_and(|raw| raw.contains(['£', '€', '¥']))
        }) {
            return Err("file: the amount is not in USD. Check the currency and try again.".into());
        }
        let date=day(&val("date"),format);
        let n=if split {
            let amt=|field:&str|->Option<i64>{ let v=val(field); if !truthy(mapping.at(field)) || text(&v).trim().is_empty() {Some(0)} else {amount(&v,decimal).map(|c| c.0)} };
            amt("debit").zip(amt("credit")).and_then(|(d,c)| d.checked_abs()?.checked_sub(c.checked_abs()?))
        }else{amount(&val("amount"),decimal).and_then(|c|c.0.checked_mul(sign))};
        let (Some(date),Some(n))=(date,n) else{return Err(format!("file: the CSV row {} has no usable date or amount",ordinal+usize::from(positional.is_none())))};
        let name=short(&val("description"),200);
        let acct=if truthy(mapping.at("account")) && truthy(&val("account")){text(&val("account")).trim().to_string()}else{account.to_string()};
        let mut id=if truthy(mapping.at("id")) && truthy(&val("id")){format!("{acct}:{}",text(&val("id")))}else{row_hash(&acct, &date, n, &name)};
        let count=seen.entry(id.clone()).or_default();*count+=1;if *count>1{id=format!("{id}:{count}");}
        accounts.insert(acct.clone());transactions.push(file_row(&acct,&date,n,name,&currency,id,*count));
    }
    let nickname = (!truthy(mapping.at("account"))).then_some("csv");
    Ok(json!({"transactions":transactions,"accounts":accounts,"institution":institution,"currency":currency,"nickname":nickname}))
}

fn fields(text: &str) -> HashMap<String,String> {
    Regex::new(r"<([A-Za-z0-9.]+)>([^<\r\n]*)").unwrap().captures_iter(text).map(|c|(c[1].to_uppercase(),c[2].trim().to_string())).collect()
}

pub fn parse_ofx(input:&str, fallback:&str, currency:&str, institution:Value)->Result<Value>{
    let split=Regex::new(r"(?i)<STMTTRN>").unwrap(); let header=split.find(input).map_or(input,|m|&input[..m.start()]);
    let ids:BTreeSet<String>=Regex::new(r"(?i)<ACCTID>([^<\r\n]+)").unwrap().captures_iter(header).map(|c|c[1].trim().to_string()).collect();
    // A transfer destination inside STMTTRN is not another statement source.
    let multiple = |pattern| {
        let tags = Regex::new(pattern).unwrap();
        let mut matches = tags.find_iter(input);
        matches.next().is_some_and(|m| m.start() >= header.len() || matches.next().is_some())
    };
    if ids.len() > 1 || multiple(r"(?i)<(?:CC|INV)?STMTRS\b[^>]*>") || multiple(r"(?i)<(?:BANK|CC|INV)ACCTFROM\b[^>]*>") {
        return Err("file: import one account per statement".into());
    }
    let account=ids.iter().next().map(String::as_str).unwrap_or(fallback);let head=fields(header);
    let mut currency = currency.to_owned();
    for code in Regex::new(r"(?i)<CURDEF>([^<\r\n]*)").unwrap().captures_iter(input) {
        currency = currency_code(&code[1], &currency)?;
    }
    let currency = currency_code(&currency, "")?;
    if Regex::new(r"(?i)<CURRENCY>").unwrap().is_match(input) {
        return Err("file: use a statement with one currency for all transactions".into());
    }
    let institution=if institution.is_null(){head.get("ORG").map_or(Value::Null,|s|json!(s))}else{institution};
    let ledger = Regex::new(r"(?is)<LEDGERBAL>(.*?)(?:</LEDGERBAL>|<AVAILBAL>|$)").unwrap()
        .captures(input).map(|c| fields(&c[1])).unwrap_or_default();
    let balance = ledger.get("BALAMT").filter(|s| amount(&json!(s), ".").is_some());
    let observed = ledger.get("DTASOF").and_then(|s| s.get(..8)).and_then(|s| day(&json!(s), "%Y%m%d"));
    let mut transactions=Vec::new();let mut seen=HashMap::<String,usize>::new();
    for(n,part)in split.split(input).skip(1).enumerate(){
        if n>=20000{return Err("file: the statement has more than 20000 transactions".into());}
        let f=fields(part.split("</STMTTRN>").next().unwrap_or(part));
        let date=f.get("DTPOSTED").and_then(|s|s.get(..8)).and_then(|s|day(&json!(s),"%Y%m%d"));let amt=f.get("TRNAMT").and_then(|s|amount(&json!(s),"."));
        let(Some(date),Some(amt))=(date,amt)else{return Err(format!("file: the statement transaction {} has no usable date or amount",n+1))};
        let name=f.get("NAME").or_else(||f.get("MEMO")).or_else(||f.get("TRNTYPE")).map_or(Value::Null,|v|short(&json!(v),200));
        let mut id=if let Some(id)=f.get("FITID").filter(|s|!s.is_empty()){format!("{account}:{id}")}else{row_hash(account, &date, amt.0, &name)};
        let count=seen.entry(id.clone()).or_default();*count+=1;if *count>1{id=format!("{id}:{count}");}
        transactions.push(file_row(account,&date,-amt.0,name,&currency,id,*count));
    }
    Ok(json!({"transactions":transactions,"accounts":[account],"institution":institution,"currency":currency,"balance":balance,"observed_at":observed,"nickname":ids.is_empty().then_some("ofx")}))
}

fn https(value:&Value)->Value{value.as_str().filter(|s|s.len()<=512&&s.starts_with("https://")&&!s.chars().any(char::is_whitespace)).map_or(Value::Null,|s|json!(s))}
fn domain(value:&Value)->Value{let Some(s)=value.as_str()else{return Value::Null};let s=s.trim().to_lowercase();let s=s.strip_prefix("https://").or_else(||s.strip_prefix("http://")).unwrap_or(&s).split('/').next().unwrap_or("").trim_start_matches("www.");if s.len()<=253&&Regex::new(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$").unwrap().is_match(s){json!(s)}else{Value::Null}}

pub(crate) fn bank_amount(value: &Value) -> Result<Cents> {
    cents(value)
        .filter(|n| !value.is_boolean() && n.0 != i64::MIN)
        .ok_or_else(|| "invalid bank amount".into())
}

pub(crate) fn required<'a>(row: &'a Value, key: &str) -> Result<&'a str> {
    row.at(key).as_str().filter(|s| !s.trim().is_empty()).ok_or_else(|| format!("missing {key}"))
}

pub(crate) fn rows<'a>(value: &'a Value, key: &str) -> Result<&'a [Value]> {
    value.at(key).as_array().map(Vec::as_slice).ok_or_else(|| format!("missing {key}"))
}

pub fn plaid_transaction(t:&Value,item:&str)->Result<Value>{
    let amount = bank_amount(t.at("amount"))?;
    required(t, "transaction_id")?;
    required(t, "account_id")?;
    let date = required(t, "date")?;
    if Day::parse_iso(date).map_err(|_| "invalid Plaid date")?.iso() != date {
        return Err("invalid Plaid date".into());
    }
    let party=t.at("counterparties").as_array().and_then(|v|v.iter().find(|c|c.s("type")=="merchant")).cloned().unwrap_or(Value::Null);
    let fallback=|a:Value,b:Value|if a.is_null(){b}else{a};
    Ok(json!({"transaction_id":t["transaction_id"],"account_id":t["account_id"],"item_id":item,"date":t["date"],"authorized_date":t.at("authorized_date"),
        "amount_cents":amount.0,"currency":fallback(t.at("iso_currency_code").clone(),t.at("unofficial_currency_code").clone()),"name":t.at("name"),"merchant_name":t.at("merchant_name"),
        "pending":i32::from(truthy(t.at("pending"))),"pending_transaction_id":t.at("pending_transaction_id"),"category_primary":t.at("personal_finance_category").at("primary"),
        "category_detailed":t.at("personal_finance_category").at("detailed"),"payment_channel":t.at("payment_channel"),"logo_url":fallback(https(t.at("logo_url")),https(party.at("logo_url"))),"website":fallback(domain(t.at("website")),domain(party.at("website")))}))
}

fn epoch_day(v:&Value)->Option<String>{let n=v.as_f64().or_else(||v.as_str()?.parse().ok())?;if !n.is_finite()||n<=0.0{return None;}let ordinal=719163i64.checked_add((n/86400.0).floor()as i64)?;Day::from_ordinal(i32::try_from(ordinal).ok()?).ok().map(|d|d.iso())}

/// The day it is here at a time in seconds.
pub(crate) fn local_day(at: i64) -> String {
    let mut tm = std::mem::MaybeUninit::<libc::tm>::zeroed();
    let tm = unsafe {
        libc::localtime_r(&at, tm.as_mut_ptr());
        tm.assume_init()
    };
    format!("{:04}-{:02}-{:02}", tm.tm_year + 1900, tm.tm_mon + 1, tm.tm_mday)
}

/// The day it was here, when that time has passed and the UTC day is a later one; else empty. A time on the
/// exact hour is a whole day, stamped at midnight or noon somewhere, so its UTC day stands.
fn own_day(v: &Value, now: i64) -> String {
    let at = v.as_f64().or_else(|| v.as_str()?.parse().ok()).unwrap_or(0.0);
    epoch_day(v).filter(|_| at % 3600.0 != 0.0 && at <= now as f64).map(|day| (local_day(at as i64), day)).filter(|(own, day)| own < day).map_or_else(String::new, |(own, _)| own)
}

/// A bank's message as one short line, without control characters or secrets.
fn message(value: &Value) -> String {
    let shown = Regex::new(r"\p{C}").unwrap().replace_all(&text(value), " ").into_owned();
    let shown = crate::net::redact(&shown, &[]);
    shown.split_whitespace().collect::<Vec<_>>().join(" ").chars().take(160).collect()
}

/// The connection a plain sentence is about: the only one it names after "connection to". Null when a name is part
/// of another one, or two connections may be at the same bank.
fn only_bank(said: &str, payload: &Value) -> Value {
    let names: Vec<(&Value, String, String)> = payload.at("connections").as_array().into_iter().flatten().filter(|c| c.is_object())
        .map(|c| (c.at("conn_id"), text(&short(if truthy(c.at("name")) { c.at("name") } else { c.at("org_name") }, 80)), text(&short(c.at("org_name"), 80)).to_lowercase())).collect();
    let held = |name: &str| Regex::new(&format!(r"\b[Cc]onnection to {}(\W|$)", regex::escape(name))).is_ok_and(|rule| rule.is_match(said));
    let found: Vec<_> = names.iter().filter(|(_, name, _)| !name.is_empty() && held(name)).collect();
    let [(conn, name, _)] = found[..] else { return Value::Null };
    let name = name.to_lowercase();
    if names.iter().filter(|(_, other, org)| other.to_lowercase().contains(&name) || org.contains(&name)).count() == 1 { (*conn).clone() } else { Value::Null }
}

/// SimpleFIN recommends 45 days at most in one request: over that it adds a notice, and it may refuse.
pub const SIMPLEFIN_WINDOW: i32 = 44;

/// Whether an entry only says that a date range over 45 days is not recommended. Plainbook never asks for that
/// many, so it says nothing about the data. One that says fewer days came than were asked for is an error.
fn range_notice(error: &Value) -> bool {
    static RULES: LazyLock<[Regex; 4]> = LazyLock::new(|| [
        r"(date|time|day)s?[ -]range|start-date|range of [0-9]+ days",
        r"exceed|recommend|capped|longer|more than|too (long|large|wide|big)",
        r"([0-9]{1,4})[ -]day",
        r"(was|were|been) (capped|cut|limited|shortened|truncated)",
    ].map(|rule| Regex::new(rule).unwrap()));
    let [range, over, days, cut] = &*RULES;
    let (code, msg) = if error.is_object() {
        if truthy(error.at("account_id")) || truthy(error.at("conn_id")) {
            return false;
        }
        (error.at("code"), error.at("msg"))
    } else {
        (&Value::Null, error)
    };
    let code = if truthy(code) { fstr(code) } else { "gen.".into() };
    let msg = if truthy(msg) { fstr(msg).to_lowercase() } else { String::new() };
    if !code.starts_with("gen.") || code == "gen.auth" || !range.is_match(&msg) || !over.is_match(&msg) {
        return false;
    }
    let limit = days.captures_iter(&msg).filter_map(|c| c[1].parse::<i32>().ok()).min();
    limit.is_some_and(|days| days >= SIMPLEFIN_WINDOW) || !cut.is_match(&msg) && (limit.is_none() || msg.contains("recommend"))
}

/// What SimpleFIN reported: a line to show, whether it can touch every account, and the accounts it names.
pub fn simplefin_reported(payload: &Value, accounts: &[Value], unread: &[Value]) -> (Option<String>, bool, BTreeSet<String>) {
    let accounts: Vec<&Value> = accounts.iter().chain(unread).collect();
    let list = |key: &str| match payload.at(key) {
        Value::Array(rows) => rows.clone(),
        other if truthy(other) => vec![other.clone()],
        _ => vec![],
    };
    let mut errors = list("errlist");
    let mut old = list("errors");
    if !accounts.is_empty() {
        errors.retain(|e| !range_notice(e));
        old.retain(|e| !range_notice(e));
    }
    let said: Vec<Value> = errors.iter().map(|e| e.at("msg").clone()).collect();
    // The old list repeats the new one, sometimes in other words. Only a sentence too many can be news.
    let extra: Vec<Value> = old.iter().filter(|e| !said.contains(e)).cloned().collect();
    if extra.len() > said.iter().filter(|msg| !old.contains(msg)).count() {
        errors.extend(extra);
    }
    let (mut lines, mut general, mut named, mut login) = (Vec::<String>::new(), false, BTreeSet::new(), false);
    for error in &errors {
        let error = if error.is_object() { error.clone() } else { json!({"msg": error, "conn_id": only_bank(&text(error), payload)}) };
        let mut name = Value::Null;
        login |= error.s("code").ends_with(".auth");
        if truthy(error.at("account_id")) {
            named.insert(fstr(error.at("account_id")));
            name = accounts.iter().find(|a| a.at("account_id") == error.at("account_id")).map_or(Value::Null, |a| a.at("name").clone());
        } else if truthy(error.at("conn_id")) {
            let conn = error.at("conn_id");
            named.extend(accounts.iter().filter(|a| a.at("conn_id") == conn || a.at("conn_id").is_null()).map(|a| a.s("account_id").to_owned()));
            name = payload.at("connections").as_array().into_iter().flatten().rfind(|c| c.at("conn_id") == conn)
                .map_or(Value::Null, |c| short(if truthy(c.at("name")) { c.at("name") } else { c.at("org_name") }, 80));
        } else {
            general = true;
        }
        // gen.api messages are for developers, not for people.
        let mut line = if error.s("code") == "gen.api" { String::new() } else { message(error.at("msg")) };
        if line.is_empty() {
            line = "the bank data could not be read".into();
        }
        if let Some(name) = name.as_str().filter(|name| !line.contains(name)) {
            line = format!("{}: {line}", message(&json!(name)));
        }
        if !lines.contains(&line) {
            lines.push(line);
        }
    }
    for account in unread {
        let name = Some(message(account.at("name"))).filter(|name| !name.is_empty()).unwrap_or_else(|| "One account".into());
        let line = format!("{name}: incomplete data was left out");
        // The bank's own message says it better.
        if !named.contains(account.s("account_id")) && !lines.contains(&line) {
            lines.push(line);
        }
    }
    let note = (!lines.is_empty()).then(|| {
        let said: String = format!("SimpleFIN: {}", lines.join("; ")).chars().take(240).collect();
        let stop = if said.ends_with(['.', '!', '?']) { "" } else { "." };
        let todo = if login { "Sign in to the bank on SimpleFIN's site, then sync again." } else { "The next sync tries again." };
        format!("{said}{stop} {todo}")
    });
    (note, general, named)
}

/// What was wrong with SimpleFIN's answer, in words for the person who syncs.
pub fn simplefin_problem(error: &str) -> String {
    match error {
        "repeated SimpleFIN account ID" => "SimpleFIN repeated an account ID. Check your connections.".into(),
        "invalid bank amount" => "SimpleFIN sent an invalid amount. Try syncing again.".into(),
        "invalid SimpleFIN date" => "SimpleFIN sent an invalid date. Try syncing again.".into(),
        "incomplete SimpleFIN balance" => "SimpleFIN sent an incomplete balance. Try syncing again.".into(),
        "conflicting SimpleFIN account lists" => "SimpleFIN sent conflicting account lists. Try syncing again.".into(),
        _ => "SimpleFIN sent an incomplete response. Try syncing again.".into(),
    }
}

/// One SimpleFIN account and its transactions. Some banks leave the list out instead of sending an empty one.
fn simplefin_account(a: &Value, conn: &Value, item: &str, today: &str) -> Result<(Value, Vec<Value>)> {
    let aid = required(a, "id")?;
    bank_amount(a.at("balance"))?;
    if !a.at("available-balance").is_null() {
        bank_amount(a.at("available-balance"))?;
    }
    let account = json!({"account_id":aid,"name":short(a.at("name"),200),"official_name":null,"type":null,"subtype":null,"mask":null,
        "balances":{"current":a.at("balance"),"available":a.at("available-balance"),"limit":null,"iso_currency_code":short(a.at("currency"),12)},
        "conn_id":a.get("conn_id").unwrap_or(conn),"balance_date":epoch_day(a.at("balance-date")).unwrap_or_default()});
    if a.get("transactions").is_none() {
        if required(a, "name").is_err() || required(a, "currency").is_err() || epoch_day(a.at("balance-date")).is_none() {
            return Err("incomplete SimpleFIN balance".into());
        }
        return Ok((account, vec![]));
    }
    let mut transactions = Vec::new();
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64);
    for t in rows(a, "transactions")? {
        let id = required(t, "id")?;
        let amount = bank_amount(t.at("amount"))?;
        let at = if epoch_day(t.at("posted")).is_some() { t.at("posted") } else { t.at("transacted_at") };
        let (given, bought) = (epoch_day(at), epoch_day(t.at("transacted_at")));
        let own = given.as_ref().map(|_| own_day(at, now));
        let date = given
            .or_else(|| (t.at("posted").as_f64() == Some(0.0) || t.at("pending") == true).then(|| today.to_owned()))
            .ok_or("invalid SimpleFIN date")?;
        let mut out=row(aid,item,&date,-amount.0,short(t.at("description"),200),a.s("currency"),&format!("{aid}:{id}"));
        let o=out.as_object_mut().unwrap();o.insert("currency".into(),short(a.at("currency"),12));o.insert("pending".into(),json!(i32::from(truthy(t.at("pending"))||!truthy(t.at("posted")))));
        if let Some(day) = bought.as_ref().filter(|day| **day <= date) {
            let own = own_day(t.at("transacted_at"), now);
            o.insert("authorized_date".into(), json!(if own.is_empty() { day } else { &own }));
        }
        if o["pending"] == 1 && own.as_ref().is_some_and(|own| !own.is_empty()) {
            // A hold keeps its UTC day here: the charge it becomes is found by that day.
            o.insert("authorized_date".into(), json!(date));
        }
        o.insert("own_day".into(), json!(own));
        o.insert("bought".into(), json!(bought.unwrap_or_default()));
        transactions.push(out);
    }
    Ok((account, transactions))
}

/// The accounts that can be read. One that can't is left out whole and named in `unread`, unless nothing is left.
pub fn simplefin(payload: &Value, item: &str, today: &str) -> Result<Value> {
    // SimpleFIN v1 and v2 use a top-level list. Also accept the bridge
    // layout with accounts grouped by connection, but never silently skip a list.
    let flat = payload.get("accounts").is_some();
    let mut input = Vec::new();
    if flat {
        input.extend(rows(payload, "accounts")?.iter().map(|a| (a, &Value::Null)));
    }
    let (mut names, mut unread, mut problem) = (Vec::new(), Vec::new(), None);
    if !flat || payload.get("connections").is_some() {
        for conn in rows(payload, "connections")? {
            let org = conn.at("org_name");
            let name = short(if truthy(org) { org } else { conn.at("name") }, 80);
            if !name.is_null() && !names.contains(&name) {
                names.push(name.clone());
            }
            if flat {
                if conn.get("accounts").is_some() {
                    return Err("conflicting SimpleFIN account lists".into());
                }
                continue;
            }
            match rows(conn, "accounts") {
                Ok(list) => input.extend(list.iter().map(|a| (a, conn.at("conn_id")))),
                Err(e) => {
                    problem.get_or_insert(e);
                    unread.push(json!({"account_id":null,"conn_id":conn.at("conn_id"),"name":name}));
                }
            }
        }
    }

    let (mut accounts, mut transactions) = (Vec::new(), Vec::new());
    for (a, conn) in &input {
        let id = a.at("id");
        let read = if id.is_string() && input.iter().filter(|(other, _)| other.at("id") == id).count() > 1 {
            Err("repeated SimpleFIN account ID".into())
        } else {
            simplefin_account(a, conn, item, today)
        };
        match read {
            Ok((account, found)) => {
                accounts.push(account);
                transactions.extend(found);
            }
            Err(e) => {
                problem.get_or_insert(e);
                unread.push(json!({"account_id":id.as_str(),"conn_id":a.get("conn_id").unwrap_or(conn),"name":short(a.at("name"),200)}));
            }
        }
    }
    if let Some(problem) = problem.filter(|_| accounts.is_empty()) {
        return Err(problem);
    }
    let institution=if names.is_empty(){Value::Null}else{json!(names.iter().map(|n|n.as_str().unwrap_or("")).collect::<Vec<_>>().join(" + ").chars().take(120).collect::<String>())};
    Ok(json!({"accounts":accounts,"transactions":transactions,"institution":institution,"unread":unread}))
}
