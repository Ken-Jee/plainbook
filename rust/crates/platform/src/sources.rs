use crate::{Result, hash};
use chrono::{Datelike, NaiveDate};
use money_core::{Cents, Day};
use regex::Regex;
use serde_json::{Value, json};
use std::collections::{BTreeSet, HashMap};
use std::io::Read;
use std::os::unix::fs::OpenOptionsExt;
use std::path::Path;
use views::py::{Get, fstr, truthy};

fn text(v: &Value) -> String { if truthy(v) { fstr(v) } else { String::new() } }
fn short(v: &Value, limit: usize) -> Value {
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
    if n == i64::MIN { None } else { Some(Cents(n)) }
}

fn day(raw: &Value, format: &str) -> Option<String> {
    let day = NaiveDate::parse_from_str(text(raw).trim(), format).ok()?;
    if !(1..=9999).contains(&day.year()) { return None; }
    Some(day.format("%Y-%m-%d").to_string())
}

pub fn read_statement(path: &Path) -> Result<Vec<u8>> {
    let file = std::fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK).open(path)
        .map_err(|e| if e.raw_os_error() == Some(libc::ELOOP) { "file: the import file is a symlink".to_string() } else if e.kind() == std::io::ErrorKind::NotFound { "file: the import file does not exist".into() } else { "file: the import file cannot be read".into() })?;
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
            if !heads.iter().any(|s| s == mapping.s(field)) { return Err(format!("file: the CSV has no {field} column named {}", fstr(mapping.at(field)))); }
        }
    }
    let mut transactions=Vec::new(); let mut accounts=BTreeSet::new(); let mut seen=HashMap::<String,usize>::new(); let mut ordinal=0;
    for record in reader.records() {
        let rec=record.map_err(|_| "file: invalid CSV")?;
        if rec.iter().all(|v| v.trim().is_empty()) { continue; }
        ordinal+=1;
        if ordinal>20000 { return Err("file: the CSV has more than 20000 rows".into()); }
        let fields:HashMap<&str,&str>=heads.iter().zip(rec.iter()).map(|(k,v)|(k.as_str(),v)).collect();
        let val=|field:&str| -> Value { fields.get(mapping.s(field)).map_or(Value::Null,|v|json!(v)) };
        if truthy(mapping.at("pending")) && text(&val("pending")).trim().to_lowercase().starts_with("pending") { continue; }
        let date=day(&val("date"),format);
        let n=if split {
            let amt=|field:&str|->Option<i64>{ let v=val(field); if !truthy(mapping.at(field)) || text(&v).trim().is_empty() {Some(0)} else {amount(&v,decimal).map(|c| c.0)} };
            amt("debit").zip(amt("credit")).and_then(|(d,c)| d.checked_abs()?.checked_sub(c.checked_abs()?))
        }else{amount(&val("amount"),decimal).and_then(|c|c.0.checked_mul(sign))};
        let (Some(date),Some(n))=(date,n) else{return Err(format!("file: the CSV row {} has no usable date or amount",ordinal+usize::from(positional.is_none())))};
        let name=short(&val("description"),200);
        let acct=if truthy(mapping.at("account")) && truthy(&val("account")){text(&val("account")).trim().chars().take(80).collect::<String>()}else{account.to_string()};
        let mut id=if truthy(mapping.at("id")) && truthy(&val("id")){format!("{acct}:{}",text(&val("id")))}else{hash(format!("{acct}|{date}|{n}|{}",fstr(&name)))[..24].to_string()};
        let count=seen.entry(id.clone()).or_default();*count+=1;if *count>1{id=format!("{id}:{count}");}
        accounts.insert(acct.clone());transactions.push(row(&acct,"",&date,n,name,currency,&id));
    }
    Ok(json!({"transactions":transactions,"accounts":accounts,"institution":institution}))
}

fn fields(text: &str) -> HashMap<String,String> {
    Regex::new(r"<([A-Za-z0-9.]+)>([^<\r\n]*)").unwrap().captures_iter(text).map(|c|(c[1].to_uppercase(),c[2].trim().to_string())).collect()
}

pub fn parse_ofx(input:&str, fallback:&str, currency:&str, institution:Value)->Result<Value>{
    let split=Regex::new(r"(?i)<STMTTRN>").unwrap(); let header=split.find(input).map_or(input,|m|&input[..m.start()]);
    let ids:BTreeSet<String>=Regex::new(r"(?i)<ACCTID>([^<\r\n]+)").unwrap().captures_iter(header).map(|c|c[1].trim().to_string()).collect();
    if ids.len()>1 || Regex::new(r"(?i)<BANKACCTFROM>").unwrap().find_iter(input).count()>1{return Err("file: import one account per statement".into());}
    let account=ids.iter().next().map(String::as_str).unwrap_or(fallback);let head=fields(header);
    let currency=head.get("CURDEF").map(String::as_str).unwrap_or(currency);
    let institution=if institution.is_null(){head.get("ORG").map_or(Value::Null,|s|json!(s))}else{institution};
    let balance=Regex::new(r"(?is)<LEDGERBAL>(.*?)(?:</LEDGERBAL>|<AVAILBAL>|$)").unwrap().captures(input).and_then(|c|fields(&c[1]).get("BALAMT").cloned()).filter(|s|amount(&json!(s),".").is_some());
    let mut transactions=Vec::new();let mut seen=HashMap::<String,usize>::new();
    for(n,part)in split.split(input).skip(1).enumerate(){
        if n>=20000{return Err("file: the statement has more than 20000 transactions".into());}
        let f=fields(part.split("</STMTTRN>").next().unwrap_or(part));
        let date=f.get("DTPOSTED").and_then(|s|s.get(..8)).and_then(|s|day(&json!(s),"%Y%m%d"));let amt=f.get("TRNAMT").and_then(|s|amount(&json!(s),"."));
        let(Some(date),Some(amt))=(date,amt)else{return Err(format!("file: the statement transaction {} has no usable date or amount",n+1))};
        let name=f.get("NAME").or_else(||f.get("MEMO")).or_else(||f.get("TRNTYPE")).map_or(Value::Null,|v|short(&json!(v),200));
        let mut id=if let Some(id)=f.get("FITID").filter(|s|!s.is_empty()){format!("{account}:{id}")}else{hash(format!("{account}|{date}|{}|{}",amt.0,fstr(&name)))[..24].to_string()};
        let count=seen.entry(id.clone()).or_default();*count+=1;if *count>1{id=format!("{id}:{count}");}
        transactions.push(row(account,"",&date,-amt.0,name,currency,&id));
    }
    Ok(json!({"transactions":transactions,"accounts":[account],"institution":institution,"balance":balance}))
}

fn https(value:&Value)->Value{value.as_str().filter(|s|s.len()<=512&&s.starts_with("https://")&&!s.chars().any(char::is_whitespace)).map_or(Value::Null,|s|json!(s))}
fn domain(value:&Value)->Value{let Some(s)=value.as_str()else{return Value::Null};let s=s.trim().to_lowercase();let s=s.strip_prefix("https://").or_else(||s.strip_prefix("http://")).unwrap_or(&s).split('/').next().unwrap_or("").trim_start_matches("www.");if s.len()<=253&&Regex::new(r"^[a-z0-9-]+(\.[a-z0-9-]+)+$").unwrap().is_match(s){json!(s)}else{Value::Null}}

pub fn plaid_transaction(t:&Value,item:&str)->Result<Value>{
    let amount=cents(t.at("amount")).ok_or("invalid Plaid amount")?;
    for key in ["transaction_id","account_id","date"]{if !t.at(key).is_string(){return Err(format!("missing {key}"));}}
    let party=t.at("counterparties").as_array().and_then(|v|v.iter().find(|c|c.s("type")=="merchant")).cloned().unwrap_or(Value::Null);
    let fallback=|a:Value,b:Value|if a.is_null(){b}else{a};
    Ok(json!({"transaction_id":t["transaction_id"],"account_id":t["account_id"],"item_id":item,"date":t["date"],"authorized_date":t.at("authorized_date"),
        "amount_cents":amount.0,"currency":fallback(t.at("iso_currency_code").clone(),t.at("unofficial_currency_code").clone()),"name":t.at("name"),"merchant_name":t.at("merchant_name"),
        "pending":i32::from(truthy(t.at("pending"))),"pending_transaction_id":t.at("pending_transaction_id"),"category_primary":t.at("personal_finance_category").at("primary"),
        "category_detailed":t.at("personal_finance_category").at("detailed"),"payment_channel":t.at("payment_channel"),"logo_url":fallback(https(t.at("logo_url")),https(party.at("logo_url"))),"website":fallback(domain(t.at("website")),domain(party.at("website")))}))
}

fn epoch_day(v:&Value)->Option<String>{let n=v.as_f64().or_else(||v.as_str()?.parse().ok())?;if !n.is_finite()||n<=0.0{return None;}let ordinal=719163i64.checked_add((n/86400.0).floor()as i64)?;Day::from_ordinal(i32::try_from(ordinal).ok()?).ok().map(|d|d.iso())}

pub fn simplefin(payload:&Value,item:&str,today:&str)->Result<Value>{
    let mut accounts=Vec::new();let mut transactions=Vec::new();let mut names=Vec::new();
    for conn in payload.at("connections").as_array().into_iter().flatten().filter(|c|c.is_object()){
        let name=short(if truthy(conn.at("org_name")){conn.at("org_name")}else{conn.at("name")},80);if !name.is_null()&&!names.contains(&name){names.push(name);}
        for a in conn.at("accounts").as_array().into_iter().flatten().filter(|a|a.is_object()&&truthy(a.at("id"))){
            let aid=fstr(a.at("id"));accounts.push(json!({"account_id":aid,"name":short(a.at("name"),200),"official_name":null,"type":null,"subtype":null,"mask":null,
                "balances":{"current":a.at("balance"),"available":a.at("available-balance"),"limit":null,"iso_currency_code":short(a.at("currency"),12)}}));
            for t in a.at("transactions").as_array().into_iter().flatten().filter(|t|t.is_object()&&truthy(t.at("id"))){
                let Some(amount)=cents(t.at("amount"))else{continue;};let date=epoch_day(t.at("posted")).or_else(||epoch_day(t.at("transacted_at"))).unwrap_or_else(||today.to_string());
                let mut out=row(&aid,item,&date,amount.0.checked_neg().ok_or("amount overflow")?,short(t.at("description"),200),a.s("currency"),&format!("{aid}:{}",fstr(t.at("id"))));
                let o=out.as_object_mut().unwrap();o.insert("currency".into(),short(a.at("currency"),12));o.insert("pending".into(),json!(i32::from(truthy(t.at("pending"))||!truthy(t.at("posted")))));transactions.push(out);
            }
        }
    }
    let institution=if names.is_empty(){Value::Null}else{json!(names.iter().map(|n|n.as_str().unwrap_or("")).collect::<Vec<_>>().join(" + ").chars().take(120).collect::<String>())};
    Ok(json!({"accounts":accounts,"transactions":transactions,"institution":institution}))
}
