use std::collections::HashSet;
use std::io::{BufRead, BufWriter, Lines, StdinLock, Stdout, Write};
use std::path::{Path, PathBuf};

use indexmap::IndexMap;
use money_core::Cents;
use receipts::feedback::{self, Host, Inputs};
use receipts::matching::{self, Bank, BankSource};
use receipts::pyv::{Fail, Obj, R, cents, rows, sql_value};
use receipts::routes::{self, Upload, View};
use receipts::tax::Tax;
use receipts::{categorize, decode, identity, json as js};
use rusqlite::Connection;
use serde_json::{Value, json};

const SNAP_KEYS: [(&str, &str); 14] = [
    ("merchants", "merchant_key"),
    ("txn_overrides", "transaction_id"),
    ("txn_splits", "transaction_id"),
    ("recurring_marks", "series_key"),
    ("bills", "id"),
    ("check_marks", "key"),
    ("item_rules", "id"),
    ("receipt_items", "receipt_id"),
    ("receipts", "id"),
    ("receipt_links", "receipt_id"),
    ("receipt_aliases", "receipt_id"),
    ("settings", "key"),
    ("folders", "id"),
    ("folder_members", "folder_id"),
];

struct Io {
    input: Lines<StdinLock<'static>>,
    out: BufWriter<Stdout>,
}

struct Harness<'a> {
    io: &'a mut Io,
}

impl Host for Harness<'_> {
    fn snap(&mut self, conn: &Connection, keys: &[(String, Value)]) -> R<Vec<Value>> {
        let mut out = vec![];
        for (table, key) in keys {
            let col = SNAP_KEYS
                .iter()
                .find(|(t, _)| t == table)
                .ok_or(Fail::Py("KeyError"))?
                .1;
            let got = rows(
                conn,
                &format!("SELECT * FROM {table} WHERE {col}=? ORDER BY rowid"),
                [sql_value(key)],
            )?;
            out.push(json!({"table": table, "key": key, "rows": got}));
        }
        Ok(out)
    }

    fn impact(&mut self, _conn: &Connection) -> R<Obj> {
        writeln!(self.io.out, "{}", json!({"call": "impact"})).unwrap();
        self.io.out.flush().unwrap();
        let line = self.io.input.next().expect("an impact answer").unwrap();
        let v: Value = serde_json::from_str(&line).unwrap();
        Ok(v["ok"].as_object().cloned().unwrap_or_default())
    }
}

struct Given(Bank);

impl BankSource for Given {
    fn view(&mut self, _conn: &Connection, _tax: &Tax) -> R<Bank> {
        Ok(self.0.clone())
    }

    fn ids(&mut self) -> R<HashSet<String>> {
        Ok(self.0.keys().cloned().collect())
    }
}

fn obj(v: &Value) -> Obj {
    v.as_object().cloned().unwrap_or_default()
}

fn bank(v: &Value) -> Bank {
    v.as_object().map_or(Bank::new(), |m| {
        m.iter().map(|(k, v)| (k.clone(), v.clone())).collect()
    })
}

fn tax(v: &Value) -> Tax {
    Tax::from_rows(v.as_array().map_or(&[][..], Vec::as_slice))
}

fn rel(data: &Path, p: &Path) -> String {
    p.strip_prefix(data)
        .unwrap_or(p)
        .to_string_lossy()
        .into_owned()
}

fn finalize(data: &Path, tmp: &str, mime: &str) -> R<String> {
    let ext = match mime {
        "image/jpeg" => "jpg",
        "image/png" => "png",
        "image/heic" => "heic",
        "application/pdf" => "pdf",
        _ => return Err(Fail::Py("KeyError")),
    };
    let inbox = data.join(routes::INBOX);
    let fin = format!("{}.{ext}", tmp.strip_suffix(".part").unwrap_or(tmp));
    std::fs::rename(inbox.join(tmp), inbox.join(&fin))
        .map_err(|_| Fail::Py("FileNotFoundError"))?;
    Ok(fin)
}

fn call(
    conn: &Connection,
    data: &Path,
    io: &mut Io,
    op: &str,
    a: &[Value],
    today: &str,
) -> R<Value> {
    let arg = |k: usize| a.get(k).cloned().unwrap_or(Value::Null);
    let opt_i = |k: usize| a.get(k).and_then(Value::as_i64);
    Ok(match op {
        "receipts" => routes::receipts(conn, &obj(&arg(0)))?,
        "receipt" => {
            let v = arg(1);
            routes::receipt(
                conn,
                arg(0).as_i64().unwrap(),
                &View::from_json(&v["txns"], &v["accounts"], &v["bank_amounts"]),
                &tax(&arg(2)),
            )?
        }
        "match_checks" => {
            let v = arg(0);
            json!(routes::match_checks(
                conn,
                &View::from_json(&v["txns"], &v["accounts"], &v["bank_amounts"]),
                &tax(&arg(1))
            )?)
        }
        "receipt_checks" => json!(routes::receipt_checks(conn, &tax(&arg(0)))?),
        "receipt_photo" => json!(rel(
            data,
            &routes::receipt_photo(conn, arg(0).as_i64().unwrap(), &obj(&arg(1)), data)?
        )),
        "receipt_token" => json!(routes::receipt_token(conn, arg(0).as_str().unwrap())?),
        "mint_receipt_token" => routes::mint_receipt_token(conn, &obj(&arg(0)))?,
        "receipt_tokens" => routes::receipt_tokens(conn, today)?,
        "revoke_receipt_token" => routes::revoke_receipt_token(conn, arg(0).as_i64().unwrap())?,
        "receipt_upload_allowed" => {
            routes::receipt_upload_allowed(conn, opt_i(0), today)?;
            Value::Null
        }
        "receipt_upload" => {
            let (tmp, mime) = (
                arg(0).as_str().unwrap().to_string(),
                arg(1).as_str().unwrap().to_string(),
            );
            let sha = arg(3).as_str().unwrap().to_string();
            let up = Upload {
                mime: &mime,
                size: arg(2).as_i64().unwrap(),
                raw_sha: &sha,
                token_id: opt_i(4),
                session: a.get(5).and_then(Value::as_str),
            };
            let mut fin: Option<String> = None;
            let got = routes::receipt_upload(conn, &up, today, &mut || {
                let f = finalize(data, &tmp, &mime)?;
                fin = Some(f.clone());
                Ok(f)
            });
            let inbox = data.join(routes::INBOX);
            match got {
                Ok((v, stamp)) => {
                    std::fs::write(data.join(routes::MARKER), format!("{stamp}\n")).unwrap();
                    v
                }
                Err(e) => {
                    if let Some(f) = fin.filter(|f| !f.contains('/') && !f.starts_with('.')) {
                        let _ = std::fs::remove_file(inbox.join(f));
                    }
                    let _ = std::fs::remove_file(inbox.join(&tmp));
                    return Err(e);
                }
            }
        }
        "delete_receipt" => {
            let rid = arg(0).as_i64().unwrap();
            let mut removed = 0;
            for p in routes::delete_receipt(conn, rid, data)? {
                if p.is_file() && std::fs::remove_file(&p).is_ok() {
                    removed += 1;
                }
            }
            routes::delete_result(rid, removed)
        }
        "categorize_run_all" => {
            let txns = arg(1).as_array().cloned();
            categorize::run_all(conn, &tax(&arg(0)), txns.as_deref())?
        }
        "match_run_job" => matching::run_job(conn, &mut Given(bank(&arg(1))), &tax(&arg(0)))?,
        "match_after_decode" => {
            let mut src = Given(bank(&arg(2)));
            let src: Option<&mut dyn BankSource> = if arg(2).is_null() {
                None
            } else {
                Some(&mut src)
            };
            matching::after_decode(conn, arg(0).as_i64().unwrap(), src, &tax(&arg(1)))?;
            Value::Null
        }
        "categorize_after_decode" => {
            let defaults =
                categorize::defaults_from_txns(arg(2).as_array().map_or(&[][..], Vec::as_slice));
            categorize::after_decode(conn, arg(0).as_i64().unwrap(), &tax(&arg(1)), &defaults)?;
            Value::Null
        }
        "identity" => {
            let rid = arg(0).as_i64().unwrap();
            let r = rows(conn, "SELECT * FROM receipts WHERE id=?", [rid])?
                .pop()
                .ok_or(Fail::Py("TypeError"))?;
            let g = |k: &str| r.get(k).and_then(Value::as_str);
            let n = rows(
                conn,
                "SELECT count(*) AS n FROM receipt_items WHERE receipt_id=?",
                [rid],
            )?[0]["n"]
                .as_i64();
            let total = cents(&r, "total_cents");
            let (key, kind) = identity::identity_key(
                g("store"),
                g("store_number"),
                g("txn_number"),
                g("purchased_at"),
                total,
                n,
            );
            let alias = match (g("store"), g("txn_number")) {
                (Some(st), Some(t)) if !t.is_empty() => {
                    Some(identity::txn_alias(st, g("store_number"), t))
                }
                _ => None,
            };
            let dup = match (&key, kind) {
                (Some(k), Some(kind)) => {
                    let lines = identity::lines_of(conn, rid)?;
                    let (f, o) = identity::find_duplicate(
                        conn,
                        rid,
                        k,
                        kind,
                        alias.as_deref(),
                        g("store").unwrap_or(""),
                        g("txn_number"),
                        g("purchased_at").unwrap_or(""),
                        total.unwrap_or(Cents::ZERO),
                        &lines,
                    )?;
                    json!([f, o])
                }
                _ => Value::Null,
            };
            json!({"key": key, "kind": kind, "alias": alias, "dup": dup})
        }
        "solve_checks" => {
            let res = decode::decode(
                &js::shots(&arg(0)),
                arg(1).as_str(),
                Some(&arg(2)).filter(|m| !m.is_null()),
            )?;
            let mem = obj(&arg(2));
            let key = format!("{}:x", res.template);
            json!({"checks": identity::checks(&res)?, "memory": identity::remember(&mem, &key, &res.taxes, res.rate_source.as_deref())?})
        }
        "keep_user" => {
            feedback::keep_user(conn, arg(0).as_i64().unwrap(), arg(1).as_str().unwrap())?;
            Value::Null
        }
        "feedback_item" | "feedback_receipt" => {
            let t = tax(&arg(1));
            let open: IndexMap<String, Value> = arg(2).as_object().map_or(IndexMap::new(), |m| {
                m.iter().map(|(k, v)| (k.clone(), v.clone())).collect()
            });
            let txns = arg(3).as_array().cloned().unwrap_or_default();
            let b = bank(&arg(4));
            let inp = Inputs {
                tax: &t,
                open: &open,
                txns: &txns,
                bank: &b,
            };
            let mut h = Harness { io };
            if op == "feedback_item" {
                feedback::feedback_item(conn, &mut h, &obj(&arg(0)), &inp)?
            } else {
                feedback::feedback_receipt(conn, &mut h, &obj(&arg(0)), &inp)?
            }
        }
        "recut" => {
            let ids: std::collections::BTreeSet<i64> =
                arg(0).as_array().map_or(Default::default(), |a| {
                    a.iter().filter_map(Value::as_i64).collect()
                });
            json!(feedback::recut(
                conn,
                &mut Harness { io },
                &ids,
                &tax(&arg(1)),
                &bank(&arg(2))
            )?)
        }
        "route" => {
            let (q, body) = (obj(&arg(2)), obj(&arg(3)));
            let v = arg(4);
            let view = || View::from_json(&v["txns"], &v["accounts"], &v["bank_amounts"]);
            match routes::route(arg(0).as_str().unwrap(), arg(1).as_str().unwrap()) {
                routes::Route::List => json!([200, routes::receipts(conn, &q)?]),
                routes::Route::Tokens => json!([200, routes::receipt_tokens(conn, today)?]),
                routes::Route::Mint => json!([201, routes::mint_receipt_token(conn, &body)?]),
                routes::Route::Revoke(n) => json!([200, routes::revoke_receipt_token(conn, n)?]),
                routes::Route::Detail(n) => {
                    json!([200, routes::receipt(conn, n, &view(), &tax(&arg(5)))?])
                }
                routes::Route::Photo(n) => {
                    json!([200, {"photo": rel(data, &routes::receipt_photo(conn, n, &q, data)?)}])
                }
                routes::Route::Delete(n) => json!([
                    200,
                    call(conn, data, io, "delete_receipt", &[json!(n)], today)?
                ]),
                routes::Route::NotFound => json!([404, {"error": "not found"}]),
            }
        }
        "sql" => {
            conn.execute_batch(arg(0).as_str().unwrap())?;
            Value::Null
        }
        other => panic!("unknown op {other}"),
    })
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let flag = |f: &str| {
        args.iter()
            .position(|a| a == f)
            .map(|p| args[p + 1].clone())
    };
    let db = PathBuf::from(flag("--db").expect("--db PATH"));
    let data = flag("--data").map_or_else(|| db.parent().unwrap().to_path_buf(), PathBuf::from);
    let today = std::env::var("MONEYHUB_TODAY").expect("MONEYHUB_TODAY");
    let conn = Connection::open(&db).unwrap();
    conn.busy_timeout(std::time::Duration::from_secs(5))
        .unwrap();
    let mut io = Io {
        input: std::io::stdin().lock().lines(),
        out: BufWriter::new(std::io::stdout()),
    };
    while let Some(line) = io.input.next() {
        let req: Value = serde_json::from_str(&line.unwrap()).unwrap();
        let op = req["op"].as_str().unwrap().to_string();
        let a = req["args"].as_array().cloned().unwrap_or_default();
        let ans = match call(&conn, &data, &mut io, &op, &a, &today) {
            Ok(v) => json!({ "ok": v }),
            Err(Fail::Api(status, message)) => {
                json!({"err": "ApiError", "status": status, "message": message})
            }
            Err(Fail::Py(class)) => json!({ "err": class }),
            Err(Fail::Sql(e)) => json!({"err": "sqlite3.Error", "detail": e.to_string()}),
        };
        writeln!(io.out, "{ans}").unwrap();
        if req.get("flush").is_some_and(|f| f.as_bool() == Some(true)) {
            io.out.flush().unwrap();
        }
    }
    io.out.flush().unwrap();
}
