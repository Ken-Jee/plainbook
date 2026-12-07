use platform::{Result, agents, credentials, sources};
use serde_json::{Value, json};
use std::io::{self, BufRead, Write};
use views::py::Get;

fn call(value: &Value) -> Result<Value> {
    let a = value.at("args").as_array().cloned().unwrap_or_default();
    let v = |i: usize| a.get(i).unwrap_or(&Value::Null);
    let s = |i: usize| a.get(i).and_then(Value::as_str).unwrap_or("");
    match value.s("fn") {
        "logos" => {
            use base64::{Engine,engine::general_purpose::STANDARD};
            use platform::logos;
            let bytes=||STANDARD.decode(v(1).s("base64")).unwrap_or_default();
            match s(0){
                "same_site"=>Ok(json!(logos::same_site(s(1),s(2)))),
                "plaid_logo_ok"=>Ok(json!(logos::plaid_logo_ok(v(1)))),
                "site_domain"=>Ok(json!(logos::site_domain(s(1)))),
                "candidates"=>Ok(json!(logos::candidates(s(1)))),
                "names_merchant"=>Ok(json!(logos::names_merchant(s(1),s(2)))),
                "dims"=>Ok(json!(logos::dims(&bytes()))),
                "raster"=>Ok(json!(logos::raster(&bytes()))),
                "merchants"=>Ok(json!(logos::merchants(v(1).as_array().map_or(&[],Vec::as_slice)))),
                "cached_file"=>Ok(json!(logos::cached_file(std::path::Path::new(s(1)),s(2)).map(|(b,t)|(STANDARD.encode(b),t)))),
                "run"=>{
                    let mut asked=vec![];
                    let pages=v(3).at("pages");
                    let mut get=|url:&str,limit:usize,_domain:&str|->std::result::Result<(String,Vec<u8>,String),String>{
                        asked.push(url.to_string());let page=pages.get(url).ok_or("OSError")?;
                        let mut data=STANDARD.decode(page[1].as_str().unwrap_or("")).map_err(|_|"OSError")?;data.truncate(limit+1);
                        Ok((page[0].as_str().unwrap_or(url).to_string(),data,page[2].as_str().unwrap_or("").to_string()))
                    };
                    let result=logos::run(v(1).as_array().map_or(&[],Vec::as_slice),std::path::Path::new(s(2)),v(3).at("max_n").as_i64().unwrap_or(60),v(3).at("retry").as_bool().unwrap_or(false),v(3).at("dry_run").as_bool().unwrap_or(false),if v(3).at("injected").as_bool()==Some(true){Some(&mut get)}else{None},v(3).at("stamp").as_str())?;
                    Ok(json!({"result":result,"asked":asked}))
                },_=>Err("unknown logo operation".into())
            }
        }
        "intake" => {
            use base64::Engine;
            use platform::intake::{catalog, pdf};
            let limits: catalog::Limits = serde_json::from_value(v(3).clone()).unwrap_or_default();
            let bytes = if v(2).get("base64").is_some() {
                base64::engine::general_purpose::STANDARD
                    .decode(v(2).s("base64"))
                    .map_err(|e| e.to_string())?
            } else {
                vec![]
            };
            let operation = (|| -> catalog::Result<Value> {
                if ["ingest","retry","load_orders"].contains(&s(0)) {
                    let mut cfg=hub_store::config::Config::from_env().map_err(|e|catalog::error("IntakeError",e))?;
                    cfg.data_dir=std::path::PathBuf::from(s(1));cfg.money_db=std::path::PathBuf::from(v(2).s("bank_db"));
                    if let Some(plugins)=v(2).at("plugins").as_str(){cfg.plugins=plugins.into();}
                    if let Some(max_mb)=v(2).at("intake_max_mb").as_u64(){cfg.intake_max_mb=max_mb;}
                    let conn=rusqlite::Connection::open(s(4)).map_err(|e|catalog::error("IntakeError",e.to_string()))?;
                    if s(0)=="load_orders" {return Ok(json!(platform::intake::orders::load(&conn,&cfg.money_db,v(2).at("result"),v(2).s("sha")).map_err(|e|catalog::error("OperationalError",e))?));}
                    let options=platform::intake::parsers::Options{account:v(2).at("account").as_str().map(str::to_string),institution:v(2).at("institution").as_str().map(str::to_string),currency:v(2).at("currency").as_str().map(str::to_string),preset:v(2).at("preset").as_str().map(str::to_string),grammar:v(2).at("grammar").as_str().map(str::to_string)};
                    let mut host=platform::plugins::Host::start(&cfg,&[]);
                    if s(0)=="retry"{return platform::intake::pipeline::retry(&conn,&cfg,&mut host,v(2).s("sha"),&options);}
                    return platform::intake::pipeline::ingest_bytes(&conn,&cfg,&mut host,&bytes,v(2).s("name"),&options);
                }
                if s(0)=="ocr" {
                    let backend=platform::intake::ocr::Backend{binary:v(2).at("binary").as_str().unwrap_or("tesseract").into(),timeout:std::time::Duration::from_secs_f64(v(2).at("timeout").as_f64().unwrap_or(30.0)),max_output:v(2).at("max_output").as_u64().unwrap_or(200*1024)as usize};
                    if v(2).s("operation")=="available"{return Ok(json!(backend.available()));}
                    return Ok(json!(backend.text(std::path::Path::new(v(2).s("path")))?));
                }
                if ["best", "parse", "order_detect", "orders", "receipt", "bill"].contains(&s(0)) {
                    use platform::intake::parsers;
                    let cfg = hub_store::config::Config::from_env()
                        .map_err(|e| catalog::error("ParserError", e))?;
                    let mut host = platform::plugins::Host::start(&cfg, &[]);
                    let options = parsers::Options {
                        account: v(2).at("account").as_str().map(str::to_string),
                        institution: v(2).at("institution").as_str().map(str::to_string),
                        currency: v(2).at("currency").as_str().map(str::to_string),
                        preset: v(2).at("preset").as_str().map(str::to_string),
                        grammar: v(2).at("grammar").as_str().map(str::to_string),
                    };
                    if s(0) == "receipt" {
                        return parsers::receipt(v(2).s("text"), options.grammar.as_deref());
                    }
                    if s(0) == "bill" {
                        return Ok(parsers::bill(v(2).s("text")).unwrap_or(Value::Null));
                    }
                    let path = std::path::Path::new(v(2).s("path"));
                    if s(0) == "best" {
                        return Ok(json!(parsers::best(
                            path, &bytes, &options, &mut host, false
                        )));
                    }
                    if s(0) == "order_detect" {
                        let selected = parsers::best(path, &bytes, &options, &mut host, false);
                        return Ok(json!(if selected.as_deref() == Some(v(2).s("parser")) {
                            0.9
                        } else {
                            0.0
                        }));
                    }
                    if s(0) == "orders" {
                        let (_, source, layout) = parsers::ORDERS
                            .iter()
                            .find(|(n, _, _)| *n == v(2).s("parser"))
                            .ok_or_else(|| catalog::error("ParserError", "unknown order parser"))?;
                        return parsers::orders(&bytes, source, layout, limits.max_bytes);
                    }
                    return parsers::parse(v(2).s("parser"), path, &bytes, &options, &mut host);
                }
                if s(0) == "pdf" {
                    return Ok(json!(pdf::text(
                        &bytes,
                        v(3).at("max_pdf_pages").as_u64().unwrap_or(500) as usize
                    )?));
                }
                if s(0) == "extract" {
                    return Ok(json!(catalog::extract(
                        &bytes,
                        std::path::Path::new(s(1)),
                        &limits
                    )?));
                }
                if s(0) == "validate" {
                    return Ok(json!(catalog::validate(&bytes, v(2).s("name"), &limits)?));
                }
                let conn = rusqlite::Connection::open(s(4))
                    .map_err(|e| catalog::error("IntakeError", e.to_string()))?;
                let cat = catalog::Catalog::new(std::path::Path::new(s(1)), &conn, limits)?;
                match s(0) {
                    "add" => Ok(json!(cat.add(
                        &bytes,
                        v(2).s("name"),
                        v(2).at("parent_sha").as_str()
                    )?)),
                    "get" => Ok(json!(cat.get(v(2).s("sha"))?)),
                    "entry" => cat.entry(v(2).s("sha")),
                    "record" => {
                        cat.record(
                            v(2).s("sha"),
                            v(2).at("parser").as_str(),
                            v(2).at("parser_version").as_str(),
                            v(2).at("status").as_str(),
                            v(2).at("error").as_str(),
                            v(2).at("rows").as_i64(),
                        )?;
                        Ok(Value::Null)
                    }
                    _ => Err(catalog::error("IntakeError", "unknown intake operation")),
                }
            })();
            Ok(match operation {
                Ok(value) => json!({"value":value}),
                Err(e) => json!({"exception":e.class,"message":e.message}),
            })
        }
        "query" => {
            let bank = hub_store::source::connect_ro(std::path::Path::new(s(0)))
                .map_err(|e| e.to_string())?;
            let hub = rusqlite::Connection::open(std::path::Path::new(s(1)))
                .map_err(|e| e.to_string())?;
            let day = money_core::Day::parse_iso(s(3)).map_err(|e| e.to_string())?;
            let query =
                platform::query::Query::new(&hub, &bank, v(2), day).map_err(|e| e.to_string())?;
            let result = match s(4) {
                "transactions" => query.transactions(v(5)),
                "summary" => query.transaction_summary(v(5)),
                "accounts" => query.accounts("accounts", None),
                "balances" => query.accounts("balances", v(5).at("account").as_str()),
                "bills" => query.bills(),
                "subscriptions" => query.subscriptions(),
                "spending" => query.spending(v(5).at("period").as_str()),
                "view_query" => platform::saved_views::run(&query, v(5)),
                _ => return Err("unknown query".into()),
            };
            Ok(match result {
                Ok(value) => value,
                Err(error) => json!({"status":error.status,"error":error.message}),
            })
        }
        "backup" => match s(0) {
            "create" => platform::backup::create(
                std::path::Path::new(s(1)),
                v(2).at("out").as_str().map(std::path::Path::new),
                v(2).at("with_files").as_bool().unwrap_or(true),
                v(2).at("stamp").as_str(),
            ),
            "inspect" => platform::backup::inspect(std::path::Path::new(s(1))),
            "restore" => platform::backup::restore(
                std::path::Path::new(s(1)),
                std::path::Path::new(v(2).s("data_dir")),
                v(2).at("force").as_bool().unwrap_or(false),
                v(2).at("dry_run").as_bool().unwrap_or(false),
            ),
            "prune" => platform::backup::prune(
                std::path::Path::new(s(1)),
                v(2).at("daily").as_u64().unwrap_or(7) as usize,
                v(2).at("weekly").as_u64().unwrap_or(4) as usize,
            ),
            _ => Err("unknown backup operation".into()),
        },
        "schedule" => {
            let jobs = v(1)
                .as_array()
                .into_iter()
                .flatten()
                .map(|j| {
                    (
                        j.s("name").to_string(),
                        j.at("every").as_f64().unwrap_or(60.0),
                    )
                })
                .collect::<Vec<_>>();
            platform::scheduler::run_due(
                &jobs,
                std::path::Path::new(s(0)),
                if s(5).is_empty() {
                    "schedule.json"
                } else {
                    s(5)
                },
                v(2).as_f64(),
                v(3).as_bool().unwrap_or(false),
                |name| {
                    let outcome = v(4).at(name);
                    if outcome.at("throw").as_bool() == Some(true) {
                        Err(platform::scheduler::JobError {
                            kind: outcome.s("kind").into(),
                            message: outcome.s("message").into(),
                        })
                    } else {
                        Ok(outcome.clone())
                    }
                },
            )
        }
        "link_once" => {
            let mut cfg = hub_store::config::Config::from_env()?;
            cfg.data_dir = std::path::PathBuf::from(s(0));
            cfg.money_db = std::path::PathBuf::from(s(1));
            let mut worker = platform::link_job::Worker::new(cfg)?;
            worker.wait = std::time::Duration::from_secs_f64(v(2).as_f64().unwrap_or(5.0));
            let mut page = |token: &str| {
                platform::link_page::serve_once(
                    token,
                    if s(4).is_empty() { "127.0.0.1" } else { s(4) },
                    v(5).as_u64().unwrap_or(0) as u16,
                    std::time::Duration::from_secs(5),
                    |url| {
                        let _ = platform::link_job::write_json(
                            std::path::Path::new(s(3)),
                            &json!({"url":url}),
                        );
                    },
                )
            };
            Ok(json!(worker.once(
                std::time::Duration::from_millis(20),
                if s(3).is_empty() {
                    None
                } else {
                    Some(&mut page)
                }
            )?))
        }
        "link_page_bind" => platform::link_page::check_bind(s(0)).map(|v| json!(v.to_string())),
        "link_page" => platform::link_page::serve_once(
            s(0),
            s(1),
            v(2).as_u64().unwrap_or(0) as u16,
            std::time::Duration::from_secs_f64(v(3).as_f64().unwrap_or(5.0)),
            |url| {
                if !s(4).is_empty() {
                    let _ = platform::link_job::write_json(
                        std::path::Path::new(s(4)),
                        &json!({"url":url}),
                    );
                }
            },
        ),
        "plaid_post" => {
            if std::env::var("MONEYHUB_TEST_PLAID_URL")
                .ok()
                .is_none_or(|s| !s.starts_with("http://127.0.0.1:"))
            {
                return Err("protocol transport probes require a loopback test URL".into());
            }
            platform::net::plaid_post(s(0), s(1), v(2), s(3), s(4)).map_err(|e| e.to_string())
        }
        "net_send" => {
            if !s(1).starts_with("http://127.0.0.1:") {
                return Err("protocol transport probes require a loopback test URL".into());
            }
            platform::net::send(s(0), s(1), None, &[])
                .map(|(status, body)| json!([status, String::from_utf8_lossy(&body)]))
                .map_err(|e| e.to_string())
        }
        "check_plaid" => platform::net::check_plaid(s(0), s(1), v(2))
            .map(|s| json!(s))
            .map_err(|e| e.to_string()),
        "simplefin_parts" => platform::net::simplefin_parts(s(0))
            .map(|(base, auth)| json!([base, auth]))
            .map_err(|e| e.to_string()),
        "decode_simplefin" => platform::simplefin_source::decode_token(s(0)).map(|s| json!(s)),
        "redact" => Ok(json!(platform::net::redact(
            s(0),
            &v(1)
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
        ))),
        "sync_source" => match s(0) {
            "plaid" => platform::plaid_source::sync(std::path::Path::new(s(1))),
            "simplefin" => platform::simplefin_source::sync(std::path::Path::new(s(1))),
            _ => Err("unknown source".into()),
        },
        "bank" => {
            let store = platform::bank::Store::open(std::path::Path::new(s(0)))?;
            let array = |key: &str| v(2).at(key).as_array().cloned().unwrap_or_default();
            match s(1) {
                "item" => {
                    store.upsert_item(v(2))?;
                    Ok(Value::Null)
                }
                "accounts" => {
                    store.upsert_accounts(v(2).s("item_id"), &array("accounts"), v(2).s("at"))?;
                    Ok(Value::Null)
                }
                "apply" => store.apply_sync(
                    v(2).s("item_id"),
                    &array("added"),
                    &array("modified"),
                    &array("removed")
                        .iter()
                        .filter_map(Value::as_str)
                        .map(str::to_string)
                        .collect::<Vec<_>>(),
                    v(2).at("cursor").as_str(),
                    v(2).at("replace").as_bool().unwrap_or(false),
                ),
                "snapshot" => {
                    let mut snapshot = json!({});
                    for table in ["items", "accounts", "balances", "transactions", "sync_runs"] {
                        snapshot[table] = json!(
                            views::db::rows(
                                &store.db,
                                &format!("SELECT * FROM {table} ORDER BY rowid"),
                                []
                            )
                            .map_err(|e| e.to_string())?
                        );
                    }
                    Ok(snapshot)
                }
                "purge" => store.purge_env(v(2).s("env")),
                _ => Err("unknown bank operation".into()),
            }
        }
        "amount" => Ok(
            sources::amount(v(0), if s(1).is_empty() { "." } else { s(1) })
                .map_or(Value::Null, |c| json!(c.0)),
        ),
        "csv" => sources::parse_csv(s(0), v(1), s(2), s(3), v(4).clone()),
        "ofx" => sources::parse_ofx(s(0), s(1), s(2), v(3).clone()),
        "plaid" => sources::plaid_transaction(v(0), s(1)),
        "simplefin" => sources::simplefin(v(0), s(1), s(2)),
        "scope" => agents::Scope::parse(v(0))
            .and_then(|v| serde_json::to_value(v).map_err(|e| e.to_string())),
        "allows" => Ok(
            agents::allows(v(0), s(1), s(2), v(3).as_str(), v(4).as_str())
                .map_or(Value::Null, |s| json!(s)),
        ),
        "canonical" => Ok(json!(agents::canonical(v(0)))),
        "password_hash" => Ok(json!(credentials::verifier(s(0))?)),
        "password_check" => Ok(json!(credentials::check(s(0), s(1)))),
        "encrypt" => Ok(json!(credentials::TokenCipher::new(s(0))?.encrypt(s(1))?)),
        "decrypt" => Ok(json!(credentials::TokenCipher::new(s(0))?.decrypt(s(1))?)),
        _ => Err("unknown function".into()),
    }
}

fn main() {
    let mut out = io::BufWriter::new(io::stdout().lock());
    for line in io::stdin().lock().lines() {
        let Ok(line) = line else { break };
        let result = serde_json::from_str::<Value>(&line)
            .map_err(|e| e.to_string())
            .and_then(|v| call(&v));
        let answer = match result {
            Ok(v) => json!({"ok":v}),
            Err(e) => json!({"error":e}),
        };
        if writeln!(out, "{answer}").and_then(|_| out.flush()).is_err() {
            break;
        }
    }
}
