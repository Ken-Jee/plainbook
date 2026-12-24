mod args;
mod entry;
mod py;
mod reads;
mod receipts;
mod store;
mod suggest;

use args::{Act, Nargs, Ns, Parser, Val};
use hub_store::config::Config;
use std::io::Write;

fn parser() -> Parser {
    let mut p = Parser::new("plainbook");
    p.subparsers("cmd");
    p.sub("serve", None).add(Act::opt("--bind")).add(Act::opt("--port").int());
    p.sub("fixture", None).add(Act::pos("path")).add(Act::opt("--as-of")).add(Act::opt("--seed").int().default(Val::Int(7)));
    p.sub("check", None);
    p.sub("migrate", None);
    p.sub("classify", None)
        .add(Act::flag("--new").help("only merchants without a stored category"))
        .add(Act::flag("--dry-run").help("profile only; print cluster counts and exit"))
        .add(Act::flag("--bills").help("match the list's unmatched bills to series (one call); counts only"));
    p.sub("bills-import", None).add(Act::pos("file"));
    p.sub("paydays", None).add(Act::pos("cadence").choices(&["weekly", "biweekly", "monthly"])).add(Act::pos("anchor"));
    p.sub("plaid-cost", None)
        .group(true, vec![Act::opt("--plan").choices(&["trial", "pay-as-you-go", "growth", "custom", "unknown", "paid"]), Act::flag("--show"), Act::flag("--clear")])
        .add(Act::opt("--items-used").int().help("lifetime Production Items (Items ever created), from the Plaid dashboard; needed with --plan trial"));
    p.sub("sync-run", None);
    p.sub("reconcile", None);
    p.sub("export-staged", None).add(Act::pos("dir"));
    p.sub("import-staged", None).add(Act::pos("dir"));
    p.sub("push-run", None).group(false, vec![
        Act::flag("--queue").help("find and queue events only (no key needed); prints due=N"),
        Act::flag("--deliver").help("send what is due (key in MONEYHUB_VAPID_KEY)"),
    ]);
    p.sub("logos-fetch", Some("build the company-logo cache (outbound: Plaid's logo, else the merchant's own site; counts only)"))
        .add(Act::opt("--max").int().default(Val::Int(60)).help(
            "try at most N merchants not in the cache yet, most charges first; cached ones are skipped before N is counted, \
             so a rerun tries the next N (left= says how many are still untried)",
        ))
        .add(Act::flag("--retry").help("try earlier misses again"))
        .add(Act::flag("--dry-run").help("count what would be tried; no network, nothing written"));
    p.sub("trial-push", Some("tell you at 7 days and 1 day before a confirmed free trial converts (counts only)"))
        .add(Act::flag("--dry-run").help("count what is due; nothing is sent or recorded"))
        .add(Act::opt("--now").help("the local time to act as (tests and replay), YYYY-MM-DDTHH:MM"));
    p.sub("trials-suggest", Some("propose free trials from the evidence; they wait on your tick in the app (counts only)"))
        .add(Act::flag("--dry-run").help("count what would be proposed; nothing is written"));
    p.sub("push-key", None).group(true, vec![
        Act::flag("--generate").help("make a key for phone alerts and print its settings lines"),
        Act::flag("--write-public").help("publish the public half of the key you set"),
    ]);
    p.sub("receipts-categorize", None);
    p.sub("receipts-match", None);
    p.sub("receipts-reconcile", None).add(Act::flag("--counts").required().help("print check ids, pass/fail and counts only"));
    p.sub("import-statements", None)
        .add(Act::pos("path").nargs(Nargs::Opt).help("the spool file (default: MONEYHUB_STATEMENTS)"))
        .add(Act::flag("--dry-run").help("validate and count; the store is opened read-only"));
    p.sub("folders", None).add(Act::flag("--json"));
    p.sub("spend", None)
        .group(true, vec![Act::opt("--folder").metavar("NAME"), Act::opt("--category").metavar("ID"), Act::flag("--all")])
        .add(Act::opt("--period").required())
        .add(Act::flag("--json"));
    p.sub("subs-suggest", Some("propose subscriptions from the evidence; they wait on your tick in the app (counts only)"))
        .add(Act::opt("--seed").help("your own facts: a 0600 JSON file (label, amount_cents, cadence, next_date, ends_on, tags, match)"))
        .add(Act::flag("--dry-run").help("count what would be proposed; nothing is written"));
    p.sub("entry-add", Some("one money entry from your own words; exit 2 when the line is not one"))
        .add(Act::opt("--text").required())
        .add(Act::opt("--ref").help("an id for the line: a resend is the same entry"))
        .add(Act::opt("--source").default(Val::Str("cli".into())).choices(&["cli", "app", "import"]))
        .add(Act::opt("--today").help("the day the line was sent (YYYY-MM-DD): 'yesterday' is the day before it"))
        .add(Act::flag("--json"));
    p.sub("subs-list", Some("list every bill and subscription you added yourself (read-only)")).add(Act::flag("--json"));
    p
}

fn worker(cmd: &str) -> Option<fn(&[String]) -> i32> {
    use workers::*;
    Some(match cmd {
        "push-run" => notify::cli,
        "push-key" => notify::push_key_cli,
        "trial-push" => trialpush::cli,
        "import-statements" => statements::cli,
        "fixture" => fixture::cli,
        _ => return None,
    })
}

pub(crate) struct Stop(pub String);

impl From<String> for Stop {
    fn from(s: String) -> Stop {
        Stop(s)
    }
}

impl From<rusqlite::Error> for Stop {
    fn from(e: rusqlite::Error) -> Stop {
        Stop(format!("sqlite3.OperationalError: {e}"))
    }
}

impl From<views::Fail> for Stop {
    fn from(f: views::Fail) -> Stop {
        Stop(match f {
            views::Fail::Api(_, m, _) => format!("moneyhub.api.ApiError: {m}"),
            views::Fail::Crash(c) => c.to_string(),
            views::Fail::Unavailable(m) => m,
        })
    }
}

impl From<rebuild::Error> for Stop {
    fn from(e: rebuild::Error) -> Stop {
        Stop(e.to_string())
    }
}

impl From<std::io::Error> for Stop {
    fn from(e: std::io::Error) -> Stop {
        Stop(format!("OSError: {e}"))
    }
}

pub(crate) type Run = Result<i32, Stop>;

pub(crate) fn open_hub(cfg: &Config) -> Result<crate::hub::Hub, Stop> {
    hub_store::config::check_private_dir(&cfg.data_dir)?;
    Ok(crate::hub::Hub::open(cfg.clone())?)
}

pub(crate) fn today() -> Result<money_core::Day, Stop> {
    Ok(crate::hub::today()?)
}

pub(crate) fn s<'a>(a: &'a Ns, k: &str) -> Option<&'a str> {
    a.get(k).and_then(Val::str)
}

pub(crate) fn on(a: &Ns, k: &str) -> bool {
    a.get(k).is_some_and(Val::on)
}

fn run(cmd: &str, a: &Ns) -> Run {
    let cfg = Config::from_env()?;
    match cmd {
        "migrate" => {
            hub_store::config::check_private_dir(&cfg.data_dir)?;
            let versions = hub_store::hubdb::migrate_only(&cfg.hub_db())?;
            println!("app store {}: schema versions {versions:?}", store::py_path(&cfg.hub_db()));
            return Ok(0);
        }
        "entry-add" => return entry::entry_add(&cfg, a),
        "check" => return store::check(&cfg),
        "receipts-categorize" => return receipts::categorize(&cfg),
        "receipts-match" => return receipts::match_job(&cfg),
        _ => {}
    }
    let period = if cmd == "spend" {
        match reads::period(a)? {
            Ok(p) => Some(p),
            Err(code) => return Ok(code),
        }
    } else {
        None
    };
    let mut hub = open_hub(&cfg)?;
    match cmd {
        "folders" | "spend" => reads::folders_cmd(&mut hub, cmd, a, period),
        "subs-suggest" => suggest::subs_suggest(&mut hub, a),
        "trials-suggest" => suggest::trials_suggest(&mut hub, a),
        "subs-list" => reads::subs_list(&mut hub, a),
        "bills-import" => store::bills_import(&mut hub, a),
        "paydays" => store::paydays(&mut hub, a),
        "plaid-cost" => store::plaid_cost(&mut hub, a),
        "export-staged" => store::export_staged(&mut hub, a),
        "import-staged" => store::import_staged(&mut hub, a),
        "receipts-reconcile" => reads::receipts_reconcile(&mut hub),
        "reconcile" => reads::reconcile(&mut hub),
        _ => Ok(1),
    }
}

pub struct ServeArgs {
    pub bind: Option<String>,
    pub port: Option<u16>,
}

pub fn serve_args(rest: &[String]) -> Result<ServeArgs, i32> {
    let argv: Vec<String> = std::iter::once("serve".to_string()).chain(rest.iter().cloned()).collect();
    let ns = match parser().parse_args(&argv) {
        Ok(ns) => ns,
        Err(e) => {
            print!("{}", e.out);
            eprint!("{}", e.err);
            return Err(e.code);
        }
    };
    let port = match ns.get("port").and_then(Val::int) {
        None | Some(0) => None,
        Some(p) => match u16::try_from(p) {
            Ok(p) => Some(p),
            Err(_) => {
                eprintln!("OverflowError: bind(): port must be 0-65535.");
                return Err(1);
            }
        },
    };
    Ok(ServeArgs { bind: s(&ns, "bind").filter(|b| !b.is_empty()).map(str::to_string), port })
}

pub fn main(argv: Vec<String>) -> i32 {
    let ns = match parser().parse_args(&argv) {
        Ok(ns) => ns,
        Err(e) => {
            print!("{}", e.out);
            eprint!("{}", e.err);
            return e.code;
        }
    };
    let cmd = s(&ns, "cmd").unwrap_or("").to_string();
    if cmd == "serve" {
        return 2;
    }
    if let Some(run) = worker(&cmd) {
        let raw = parser().raw_ints();
        let Ok(ns) = raw.parse_args(&argv) else { return 2 };
        let code = run(&raw.canonical(&cmd, &ns));
        let _ = std::io::stdout().flush();
        return code;
    }
    let code = match run(&cmd, &ns) {
        Ok(code) => code,
        Err(Stop(msg)) => {
            let _ = std::io::stdout().flush();
            eprintln!("{msg}");
            1
        }
    };
    let _ = std::io::stdout().flush();
    code
}

#[cfg(test)]
mod tests {
    use super::*;

    fn parse(args: &[&str]) -> Result<Ns, args::Exit> {
        parser().parse_args(&args.iter().map(|a| a.to_string()).collect::<Vec<_>>())
    }

    fn parsed(args: &[&str]) -> Ns {
        match parse(args) {
            Ok(ns) => ns,
            Err(e) => panic!("{args:?} rejected (exit {}): {}", e.code, e.err),
        }
    }

    #[test]
    fn subs_suggest_takes_only_seed_and_dry_run() {
        parsed(&["subs-suggest", "--seed", "s.json", "--dry-run"]);
        for gone in ["--export", "--matched"] {
            let err = parse(&["subs-suggest", gone, "rows.csv"]).err().expect("option must be rejected");
            assert_eq!(err.code, 2, "{gone}");
        }
    }

    #[test]
    fn plaid_cost_takes_each_plan_and_the_older_paid() {
        for plan in ["trial", "pay-as-you-go", "growth", "custom", "unknown", "paid"] {
            assert_eq!(s(&parsed(&["plaid-cost", "--plan", plan]), "plan"), Some(plan));
        }
        assert_eq!(parse(&["plaid-cost", "--plan", "free"]).err().map(|e| e.code), Some(2));
    }

    #[test]
    fn entry_add_source_matches_the_public_help() {
        let ns = parsed(&["entry-add", "--text", "lunch 12", "--source", "cli"]);
        assert_eq!(s(&ns, "source"), Some("cli"));
        let ns = parsed(&["entry-add", "--text", "lunch 12"]);
        assert_eq!(s(&ns, "source"), Some("cli"));
        for ok in ["app", "import"] {
            parsed(&["entry-add", "--text", "lunch 12", "--source", ok]);
        }
        assert_eq!(parse(&["entry-add", "--text", "lunch 12", "--source", "sms"]).err().map(|e| e.code), Some(2));
    }
}
