use hub_store::config::Config;
use money_core::Day;
use serde_json::{Value, json};
use views::py::{Get, fstr};
const COMMANDS: &[&str] = &["bal", "spent", "due", "subs", "txn", "cats", "trial"];
fn usage(cmd: &str) -> String {
    format!(
        "{}",
        match cmd {
            "bal" => "bal [--json]",
            "spent" => "spent [week|month|YYYY-MM] [--json]",
            "due" => "due [days] [--json]",
            "subs" => "subs [--json]",
            "txn" => "txn <search> [--limit N] [--json]",
            "cats" => "cats [month|YYYY-MM] [--json]",
            "trial" => "trial [--json]",
            _ => "plainbook short <bal|spent|due|subs|txn|cats|trial> [args]",
        }
    )
}
fn money(v: &Value) -> String {
    let Some(cents) = v.as_i64() else {
        return String::new();
    };
    let n = cents.unsigned_abs();
    let dollars = (n / 100).to_string();
    let mut out = String::new();
    for (i, c) in dollars.chars().enumerate() {
        if i > 0 && (dollars.len() - i) % 3 == 0 {
            out.push(',');
        }
        out.push(c);
    }
    format!("{}${out}.{:02}", if cents < 0 { "-" } else { "" }, n % 100)
}
fn clean(value: &str) -> String {
    value
        .chars()
        .filter_map(|c| {
            if ['\t', '\r', '\n'].contains(&c) {
                Some(' ')
            } else if c.is_control() || matches!(c as u32, 0x2028 | 0x2029) || format_char(c) {
                None
            } else {
                Some(c)
            }
        })
        .collect::<String>()
        .trim()
        .to_string()
}
fn format_char(c: char) -> bool {
    matches!(c as u32,0x00ad|0x0600..=0x0605|0x061c|0x06dd|0x070f|0x0890..=0x0891|0x08e2|0x180e|0x200b..=0x200f|0x202a..=0x202e|0x2060..=0x2064|0x2066..=0x206f|0xfeff|0xfff9..=0xfffb|0x110bd|0x110cd|0x13430..=0x13438|0x1bca0..=0x1bca3|0x1d173..=0x1d17a|0xe0001|0xe0020..=0xe007f)
}
fn table(headers: &[&str], rows: Vec<Vec<String>>, right: &[usize]) {
    let rows = rows
        .into_iter()
        .map(|r| r.into_iter().map(|s| clean(&s)).collect::<Vec<_>>())
        .collect::<Vec<_>>();
    let widths = headers
        .iter()
        .enumerate()
        .map(|(i, h)| {
            rows.iter()
                .map(|r| r.get(i).map_or(0, |s| s.chars().count()))
                .max()
                .unwrap_or(0)
                .max(h.len())
        })
        .collect::<Vec<_>>();
    let line = |cells: Vec<String>| {
        cells
            .iter()
            .enumerate()
            .map(|(i, s)| {
                let padding = " ".repeat(widths[i].saturating_sub(s.chars().count()));
                if right.contains(&i) {
                    format!("{padding}{s}")
                } else {
                    format!("{s}{padding}")
                }
            })
            .collect::<Vec<_>>()
            .join("  ")
            .trim_end()
            .to_string()
    };
    let header = line(headers.iter().map(|s| s.to_string()).collect());
    if unsafe { libc::isatty(1) } == 1
        && std::env::var_os("NO_COLOR").is_none()
        && std::env::var("TERM").as_deref() != Ok("dumb")
    {
        println!("\x1b[1m{header}\x1b[0m");
    } else {
        println!("{header}");
    }
    for row in rows {
        println!("{}", line(row));
    }
}
fn preferred(value: &Value, keys: &[&str]) -> String {
    keys.iter()
        .map(|k| value.s(k))
        .find(|s| !s.is_empty())
        .unwrap_or("")
        .to_string()
}
fn rows(value: &Value, key: &str) -> Vec<Value> {
    value.at(key).as_array().cloned().unwrap_or_default()
}
pub fn aliases() -> i32 {
    for cmd in COMMANDS {
        println!("alias {cmd}='plainbook short {cmd}'");
    }
    0
}
pub fn run(argv: &[String]) -> i32 {
    let Some(cmd) = argv.first().map(String::as_str) else {
        eprintln!("usage: {}", usage(""));
        return 2;
    };
    if !COMMANDS.contains(&cmd) {
        eprintln!(
            "plainbook short: unknown command {cmd}\nusage: {}",
            usage("")
        );
        return 2;
    }
    let bad = |e: &str| {
        eprintln!("plainbook {cmd}: {e}\nusage: {}", usage(cmd));
        2
    };
    let (mut json_mode, mut help, mut args, mut limit) = (false, false, Vec::new(), 100i64);
    let mut input = argv[1..].iter();
    while let Some(arg) = input.next() {
        match arg.as_str() {
            "--json" => json_mode = true,
            "-h" | "--help" => help = true,
            "--limit" if cmd == "txn" => {
                let Some(raw) = input.next() else {
                    return bad("--limit needs a value");
                };
                let Ok(n) = raw.parse() else {
                    return bad("--limit must be a whole number");
                };
                limit = n;
            }
            _ if arg.starts_with("--limit=") && cmd == "txn" => {
                let Ok(n) = arg[8..].parse() else {
                    return bad("--limit must be a whole number");
                };
                limit = n;
            }
            _ if arg.starts_with('-') && arg != "-" => {
                return bad(&format!("unknown option {arg}"));
            }
            _ => args.push(arg.clone()),
        }
    }
    if help {
        println!("usage: {}", usage(cmd));
        return 0;
    }
    if ["bal", "subs", "trial"].contains(&cmd) && !args.is_empty() {
        return bad("takes no arguments");
    }
    if ["spent", "cats", "due"].contains(&cmd) && args.len() > 1 {
        return bad("takes at most one argument");
    }
    if cmd == "txn" && args.is_empty() {
        return bad("needs a search");
    }
    if !(1..=500).contains(&limit) {
        return bad("--limit must be from 1 to 500");
    }
    let days = if cmd == "due" {
        match args.first().map(|s| s.parse::<i64>()).transpose() {
            Ok(n) => n.unwrap_or(14),
            Err(_) => return bad("days must be a whole number"),
        }
    } else {
        14
    };
    if !(0..=365).contains(&days) {
        return bad("days must be from 0 to 365");
    }
    let cfg = match Config::from_env() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("{e}");
            return 3;
        }
    };
    for path in [&cfg.money_db, &cfg.hub_db()] {
        if !path.exists() {
            eprintln!(
                "plainbook: no store at {}; set MONEYHUB_DATA_DIR or run `plainbook demo`",
                path.display()
            );
            return 3;
        }
    }
    let store = (|| -> Result<_, String> {
        let hub = views::db::open_ro(&cfg.hub_db()).map_err(|e| e.to_string())?;
        let version: Option<i64> = hub
            .query_row("SELECT max(version) FROM schema_migrations", [], |r| {
                r.get(0)
            })
            .map_err(|_| "upgrade")?;
        let seeded: bool = hub
            .query_row("SELECT EXISTS(SELECT 1 FROM taxonomy)", [], |r| r.get(0))
            .map_err(|_| "upgrade")?;
        if version != Some(*hub_store::hubdb::SCHEMA.end()) || !seeded {
            return Err("upgrade".into());
        }
        let bank = hub_store::source::connect_ro(&cfg.money_db).map_err(|e| e.to_string())?;
        Ok((hub, bank))
    })();
    let (hub, bank) = match store {
        Ok(s) => s,
        Err(_) => {
            eprintln!(
                "plainbook: the store at {} needs an upgrade; run `plainbook migrate`",
                cfg.hub_db().display()
            );
            return 3;
        }
    };
    let result = (|| -> Result<Value, String> {
        let today = crate::hub::today()?;
        let grants = Value::Array(
            ["accounts", "balances", "transactions", "bills"]
                .iter()
                .map(|k| json!({"data_type":k,"mode":"read","redaction":"full"}))
                .collect(),
        );
        let q =
            platform::query::Query::new(&hub, &bank, &grants, today).map_err(|e| e.to_string())?;
        let period = match args.first().map(String::as_str).unwrap_or("this_month") {
            "month" => "this_month",
            "week" if cmd == "spent" => "this_week",
            s => s,
        };
        match cmd {
            "bal" => q.accounts("balances", None).map_err(|e| e.to_string()),
            "spent" | "cats" => q.spending(Some(period)).map_err(|e| e.to_string()),
            "subs" => q.subscriptions().map_err(|e| e.to_string()),
            "txn" => q
                .transactions(&json!({"query":args.join(" "),"limit":limit}))
                .map_err(|e| e.to_string()),
            "trial" => {
                let bills = views::db::rows(
                    &hub,
                    "SELECT * FROM bills WHERE trial_state IS NOT NULL ORDER BY trial_ends_on,id",
                    [],
                )
                .map_err(|e| e.to_string())?;
                let items = views::trials::banner(&bills, today);
                Ok(json!({"count":items.len(),"trials":items}))
            }
            "due" => {
                let end = today.add_days(days).map_err(|e| e.to_string())?;
                let stores = rebuild::Stores { money: &bank, hub: &hub };
                let app = rebuild::rebuild_shared(&stores, today, false).map_err(|e| e.to_string())?;
                let (plan, last) = (app.at("projection"), end.iso());
                let mut items = vec![];
                for mut bill in rows(&q.bills().map_err(|e| e.to_string())?, "bills") {
                    // A bank bill's next date already skips a charge paid today; its earlier dates are not due again.
                    let next = Day::parse_iso(bill.s("next_date")).ok().filter(|_| bill.s("origin") == "bank");
                    let from = next.map_or(today, |d| d.max(today));
                    let key = bill.at("id").as_str().map_or_else(|| format!("bill:{}", bill.at("id")), str::to_string);
                    if plan.at("series").get(&key).is_some() {
                        // The app's own dates: a late bill, a moved one on its new day, none that you skipped.
                        let next = plan.at("occurrences").as_array().into_iter().flatten().find(|o| o.s("key") == key);
                        if let Some(o) = next.filter(|o| o.s("date") <= last.as_str()) {
                            for (to, from) in [("due_on", "date"), ("amount_cents", "amount_cents"), ("late", "late")] {
                                bill[to] = o.at(from).clone();
                            }
                            items.push(bill);
                        }
                    } else if let Some(day) = rebuild::bills::occurrences(&bill, from, end, today)
                        .map_err(|e| e.to_string())?
                        .first()
                    {
                        bill["due_on"] = json!(day.iso());
                        items.push(bill);
                    }
                }
                items.sort_by(|a, b| {
                    platform::query::bill_sort_key(a, "due_on")
                        .cmp(&platform::query::bill_sort_key(b, "due_on"))
                });
                Ok(
                    json!({"count":items.len(),"bills":items,"days":days,"from":today.iso(),"to":end.iso()}),
                )
            }
            _ => unreachable!(),
        }
    })();
    let value = match result {
        Ok(v) => v,
        Err(e) => return bad(&e),
    };
    if json_mode {
        println!("{}", views::json::dumps_spaced(&value));
        return 0;
    }
    match cmd {
        "bal" => {
            table(
                &["ACCOUNT", "TYPE", "BALANCE", "AVAILABLE"],
                rows(&value, "balances")
                    .iter()
                    .map(|r| {
                        vec![
                            preferred(r.at("untrusted"), &["name", "official_name"]).into(),
                            [r.s("type"), r.s("subtype")]
                                .into_iter()
                                .filter(|s| !s.is_empty())
                                .collect::<Vec<_>>()
                                .join("/"),
                            money(r.at("current_cents")),
                            money(r.at("available_cents")),
                        ]
                    })
                    .collect(),
                &[2, 3],
            );
            println!("Net worth {}{}", money(value.at("net_worth_cents")), if value.at("net_worth").is("complete") { "" } else { " (incomplete; known subtotal)" });
        }
        "spent" | "cats" => {
            let total = value.i("total_cents");
            let result = rows(&value, "by_category")
                .iter()
                .map(|r| {
                    let mut cells = vec![preferred(r, &["label", "category"])];
                    if cmd == "cats" {
                        cells.push(r.s("path").into());
                    }
                    cells.extend([
                        money(r.at("amount_cents")),
                        if total == 0 {
                            "0%".into()
                        } else {
                            format!("{:.0}%", 100.0 * r.i("amount_cents") as f64 / total as f64)
                        },
                    ]);
                    cells
                })
                .collect();
            table(
                if cmd == "cats" {
                    &["CATEGORY", "PATH", "SPENT", "SHARE"]
                } else {
                    &["CATEGORY", "SPENT", "SHARE"]
                },
                result,
                if cmd == "cats" { &[2, 3] } else { &[1, 2] },
            );
            println!(
                "Spent {} from {} to {} over {} charges{}",
                money(value.at("total_cents")),
                value.s("from"),
                value.s("to"),
                value.i("transaction_count"),
                if cmd == "spent" {
                    format!("; income {}", money(value.at("income_cents")))
                } else {
                    String::new()
                }
            );
        }
        "subs" => {
            table(
                &["SUBSCRIPTION", "CADENCE", "EACH", "YEARLY", "NEXT", "LAST"],
                rows(&value, "subscriptions")
                    .iter()
                    .map(|r| {
                        vec![
                            preferred(r.at("untrusted"), &["merchant", "merchant_key"]),
                            r.s("cadence").into(),
                            money(r.at("typical_cents")),
                            money(r.at("yearly_cents")),
                            r.s("next_expected").into(),
                            r.s("last_seen").into(),
                        ]
                    })
                    .collect(),
                &[2, 3],
            );
            println!(
                "{} subscriptions, {}/month, {}/year",
                value.i("count"),
                money(value.at("monthly_cents")),
                money(value.at("yearly_cents"))
            );
        }
        "due" => {
            table(
                &["DUE", "BILL", "AMOUNT", "CADENCE"],
                rows(&value, "bills")
                    .iter()
                    .map(|r| {
                        vec![
                            r.s("due_on").into(),
                            preferred(r.at("untrusted"), &["label", "note"]),
                            format!(
                                "{}{}",
                                if r.i("variable") != 0 { "~" } else { "" },
                                money(r.at("amount_cents"))
                            ),
                            r.s("cadence").into(),
                        ]
                    })
                    .collect(),
                &[2],
            );
            println!("{} bills due in the next {days} days", value.i("count"));
        }
        "txn" => {
            table(
                &["DATE", "MERCHANT", "CATEGORY", "AMOUNT"],
                rows(&value, "items")
                    .iter()
                    .map(|r| {
                        vec![
                            r.s("date").into(),
                            preferred(r.at("untrusted"), &["merchant", "name", "merchant_name"]),
                            preferred(r, &["category_path", "category"]),
                            money(r.at("amount_cents")),
                        ]
                    })
                    .collect(),
                &[3],
            );
            if value.at("truncated").as_bool() == Some(true) {
                println!("{} of {} matches", value.i("count"), value.i("total"));
            }
        }
        "trial" => {
            table(
                &["ENDS", "DAYS", "AMOUNT", "TRIAL", "PHASE"],
                rows(&value, "trials")
                    .iter()
                    .map(|r| {
                        vec![
                            r.s("trial_ends_on").into(),
                            fstr(r.at("days_left")),
                            money(r.at("amount_cents")),
                            r.s("label").into(),
                            r.s("phase").into(),
                        ]
                    })
                    .collect(),
                &[1, 2],
            );
            println!("{} free trials converting soon", value.i("count"));
        }
        _ => {}
    }
    0
}
