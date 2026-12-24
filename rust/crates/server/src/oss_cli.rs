use hub_store::config::Config;
use platform::{bank::Store, credentials::TokenCipher, file_import::Settings};
use serde_json::json;
use std::{
    collections::BTreeMap,
    io::{self, Write},
};
use views::py::Get;
fn parse(
    args: &[String],
    allowed: &[&str],
    position: bool,
) -> Result<BTreeMap<String, String>, String> {
    let mut out = BTreeMap::new();
    let mut i = 0;
    while i < args.len() {
        let arg = &args[i];
        if let Some(option) = arg.strip_prefix("--") {
            let (key, inline) = option
                .split_once('=')
                .map_or((option, None), |(k, v)| (k, Some(v)));
            if !allowed.contains(&key) {
                return Err(format!("unrecognized argument --{key}"));
            }
            let value = if let Some(value) = inline {
                value.to_string()
            } else {
                i += 1;
                args.get(i)
                    .cloned()
                    .ok_or_else(|| format!("--{key} needs a value"))?
            };
            out.insert(key.into(), value);
        } else if position && !out.contains_key("path") {
            out.insert("path".into(), arg.clone());
        } else {
            return Err("unrecognized argument".into());
        }
        i += 1;
    }
    Ok(out)
}
fn stdin_secret(trim: bool) -> Result<String, String> {
    struct Echo(Option<libc::termios>);
    impl Drop for Echo {
        fn drop(&mut self) {
            if let Some(old) = self.0 {
                unsafe {
                    libc::tcsetattr(0, libc::TCSANOW, &old);
                }
            }
        }
    }
    let mut echo = Echo(None);
    unsafe {
        if libc::isatty(0) == 1 {
            let mut old = std::mem::MaybeUninit::<libc::termios>::uninit();
            if libc::tcgetattr(0, old.as_mut_ptr()) == 0 {
                let old = old.assume_init();
                let mut noecho = old;
                noecho.c_lflag &= !libc::ECHO;
                if libc::tcsetattr(0, libc::TCSANOW, &noecho) == 0 {
                    echo.0 = Some(old);
                }
            }
        }
    }
    let mut raw = String::new();
    io::stdin()
        .read_line(&mut raw)
        .map_err(|_| "cannot read stdin")?;
    Ok(if trim {
        raw.trim().to_string()
    } else {
        raw.trim_end_matches(['\r', '\n']).to_string()
    })
}
extern "C" fn terminate(signal: i32) {
    platform::STOP.store(signal, std::sync::atomic::Ordering::SeqCst);
}
pub(crate) fn signals() {
    unsafe {
        libc::signal(libc::SIGTERM, terminate as *const () as libc::sighandler_t);
        libc::signal(libc::SIGINT, terminate as *const () as libc::sighandler_t);
    }
}
pub(crate) fn stopped() -> i32 {
    platform::STOP.load(std::sync::atomic::Ordering::SeqCst)
}
pub(crate) fn pause(seconds: u64) {
    for _ in 0..seconds * 10 {
        if stopped() != 0 {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(100));
    }
}
/// The link page is plain HTTP, so its Plaid tokens would cross the network in clear: serve it on
/// loopback unless the owner asks for a private-network address with --lan.
fn link_page_bind(bind: &str, lan: bool) -> Result<(), String> {
    let loopback = bind.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback());
    if !loopback && !lan {
        return Err(format!(
            "link --page serves plain HTTP, so it listens on loopback only; add --lan to serve it on {bind} (link tokens then cross your network unencrypted)"
        ));
    }
    if !loopback {
        println!("link: warning: the page is plain HTTP; anyone on this network can watch its link tokens");
    }
    Ok(())
}
fn link_command(argv: &[String]) -> i32 {
    signals();
    let watch = argv.iter().any(|s| s == "--watch");
    let page_mode = argv.iter().any(|s| s == "--page");
    let lan = argv.iter().any(|s| s == "--lan");
    let rest = argv
        .iter()
        .skip(1)
        .filter(|s| !["--watch", "--page", "--lan"].contains(&s.as_str()))
        .cloned()
        .collect::<Vec<_>>();
    let result = (|| -> Result<(), String> {
        let args = parse(&rest, &["bind", "port"], false)?;
        let cfg = Config::from_env()?;
        let worker = platform::link_job::Worker::new(cfg.clone())?;
        let bind = args.get("bind").cloned().unwrap_or(cfg.bind);
        if page_mode {
            link_page_bind(&bind, lan)?;
        }
        let port = args
            .get("port")
            .map(|p| p.parse::<u16>().map_err(|_| "bad port"))
            .transpose()?
            .unwrap_or(0);
        let mut page = |token: &str| {
            platform::link_page::serve_once(
                token,
                &bind,
                port,
                std::time::Duration::from_secs(600),
                |url| {
                    println!("link: open {url} in a browser");
                    let _ = io::stdout().flush();
                },
            )
        };
        loop {
            let handled = worker.once(
                std::time::Duration::from_millis(250),
                if page_mode { Some(&mut page) } else { None },
            )?;
            if !watch {
                println!(
                    "link {}",
                    views::json::dumps_spaced(&json!({"handled":handled}))
                );
                return Ok(());
            }
            if stopped() != 0 {
                return Ok(());
            }
            if handled.is_none() {
                pause(2);
            }
        }
    })();
    if stopped() != 0 {
        return 128 + stopped();
    }
    match result {
        Ok(()) => 0,
        Err(e) => {
            println!("STOP: {e}");
            1
        }
    }
}
fn sync_once(cfg: &Config, only: Option<&str>) -> Result<i32, String> {
    let (mut result, source) = crate::oss_jobs::sync(cfg, only)?;
    if !source {
        println!("sync: {}", crate::oss_jobs::NO_SOURCE);
    }
    let success = source && ["done", "skipped"].contains(&result.s("state"));
    result["error"] = json!(views::py::truthy(
        result.get("error").unwrap_or(&serde_json::Value::Null)
    ));
    println!("sync {}", views::json::dumps_spaced(&result));
    Ok(if success { 0 } else { 1 })
}
fn sync_command(argv: &[String]) -> i32 {
    signals();
    let result = (|| -> Result<i32, String> {
        let cfg = Config::from_env()?;
        if argv.len() == 1 {
            return sync_once(&cfg, None);
        }
        if argv.len() != 2 || argv[1] != "--watch" {
            return Err("usage: plainbook sync [--watch]".into());
        }
        let mut helper = platform::setup::Helper::start(&cfg)
            .inspect_err(|e| println!("setup: the app can't hand this helper bank keys ({e})"))
            .ok();
        let busy = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        loop {
            if stopped() != 0 {
                return Ok(128 + stopped());
            }
            let set_up = match helper.as_mut().map(|h| h.tick()) {
                Some(Err(e)) => {
                    println!("setup: {e}");
                    vec![]
                }
                done => done.and_then(Result::ok).unwrap_or_default(),
            };
            for source in set_up {
                println!("setup: {source} saved");
                let _ = sync_once(&cfg, Some(&source))?;
            }
            if cfg.data_dir.join("sync-request").exists() {
                let _ = sync_once(&cfg, None)?;
            }
            let jobs: Vec<(String, f64)> = crate::oss_jobs::sources(&cfg)
                .into_iter()
                .map(|name| {
                    let every = if name == "simplefin" { 14400.0 } else { 1800.0 };
                    (if cfg.bank_source.as_deref() == Some(&name) { "sync".into() } else { format!("sync-{name}") }, every)
                })
                .collect();
            let out = platform::scheduler::run_due(
                &jobs,
                &cfg.data_dir,
                "sync-schedule.json",
                None,
                false,
                |job| {
                    let only = job.strip_prefix("sync-").or(cfg.bank_source.as_deref());
                    let (res, source) =
                        crate::oss_jobs::sync(&cfg, only).map_err(platform::scheduler::JobError::from)?;
                    if !source {
                        return Ok(json!({"state":"skipped"}));
                    }
                    let mut out = json!({"state":if ["done","skipped"].contains(&res.s("state")){"ok"}else{"failed"},"error":res.at("error")});
                    for key in ["added", "modified", "removed"] {
                        if let Some(n) = res.get(key) {
                            out[key] = n.clone();
                        }
                    }
                    Ok(out)
                },
            )?;
            for (name, row) in out.as_object().into_iter().flatten() {
                if row.s("state") != "wait" {
                    println!(
                        "scheduler: {name} {}{}",
                        row.s("state"),
                        row.at("error")
                            .as_str()
                            .map(|e| format!(" ({e})"))
                            .unwrap_or_default()
                    );
                }
            }
            if cfg.data_dir.join("link/request.json").exists()
                && !busy.swap(true, std::sync::atomic::Ordering::SeqCst)
            {
                let busy = busy.clone();
                let cfg = cfg.clone();
                std::thread::spawn(move || {
                    if let Ok(worker) = platform::link_job::Worker::new(cfg) {
                        let _ = worker.once(std::time::Duration::from_millis(250), None);
                    }
                    busy.store(false, std::sync::atomic::Ordering::SeqCst);
                });
            }
            let _ = io::stdout().flush();
            pause(2);
        }
    })();
    if stopped() != 0 {
        return 128 + stopped();
    }
    match result {
        Ok(code) => code,
        Err(e) => {
            println!("STOP: {e}");
            1
        }
    }
}
fn backup_command(argv: &[String]) -> i32 {
    use platform::backup::RestoredAccess;
    let restore = argv[0] == "restore";
    let reset = argv.iter().any(|a| a == "--reset-access");
    let no_files = argv.iter().any(|a| a == "--no-files");
    let force = argv.iter().any(|a| a == "--force");
    let dry = argv.iter().any(|a| a == "--dry-run");
    if argv.iter().skip(1).any(|a| a == "--help" || a == "-h") {
        println!("usage: plainbook {} [options]", argv[0]);
        return 0;
    }
    let rest = argv
        .iter()
        .skip(1)
        .filter(|a| {
            !if restore {
                ["--force", "--dry-run", "--reset-access"].contains(&a.as_str())
            } else {
                a.as_str() == "--no-files"
            }
        })
        .cloned()
        .collect::<Vec<_>>();
    let args = match parse(&rest, if restore { &[] } else { &["out"] }, restore) {
        Ok(args) => args,
        Err(e) => {
            eprintln!("plainbook: error: {e}");
            return 2;
        }
    };
    if restore && !args.contains_key("path") {
        eprintln!("plainbook: error: archive file is required");
        return 2;
    }
    let result = (|| -> Result<(), String> {
        let cfg = Config::from_env()?;
        hub_store::config::check_private_dir(&cfg.data_dir)?;
        if restore {
            let path = &args["path"];
            if reset && cfg.no_auth {
                return Err("Turn off MONEYHUB_NO_AUTH before resetting access.".into());
            }
            let access = if reset { RestoredAccess::Reset } else { RestoredAccess::Preserve };
            let got = platform::backup::restore_paths(
                std::path::Path::new(path), &platform::backup::Paths::configured(&cfg), force, dry, access,
            )?;
            println!(
                "restore {path}: {} files, schema v{}, checkpoint={}{}{}",
                got.i("files"),
                got.at("schema"),
                got.s("checkpoint"),
                if dry { " (dry run)" } else { "" },
                got.at("moved_aside")
                    .as_str()
                    .map(|p| format!(", old files in {p}"))
                    .unwrap_or_default()
            );
            if !dry {
                if reset {
                    println!("Access reset. Sessions, passkeys, assistant keys, receipt upload keys and push subscriptions ended. The in-app password was removed.");
                    println!("Keep the app private. Check the server password or PIN before restart. If neither is set, use the new setup code at startup.");
                } else {
                    println!("Keep the app private. This backup can bring back an old password, sessions, passkeys, assistant keys, receipt upload keys and push subscriptions.");
                    println!("Review them before allowing access. If in doubt, restore again with --force --reset-access before restarting.");
                }
            }
        } else {
            let got = platform::backup::create_paths(
                &platform::backup::Paths::configured(&cfg),
                args.get("out").map(std::path::Path::new),
                !no_files,
                None,
                None,
            )?;
            println!(
                "backup {} ({}, {} files, schema v{}, checkpoint={})",
                got.s("file"),
                platform::size_text(got.i("bytes") as u64, false),
                got.i("files"),
                got.at("schema"),
                got.s("checkpoint")
            );
        }
        Ok(())
    })();
    match result {
        Ok(()) => 0,
        Err(e) => {
            println!("STOP: {e}");
            1
        }
    }
}

fn demo_command(argv:&[String])->i32 {
    let result=(||->Result<(),String>{
        let args=parse(&argv[1..],&["bind","port"],false)?;
        let mut cfg=Config::from_env()?;
        let announce=!cfg.no_auth && cfg.pin.is_none();
        cfg.data_dir=cfg.data_dir.join("demo");
        cfg.money_db=cfg.data_dir.join("bank.sqlite");
        cfg.statements=cfg.data_dir.join("bill-statements.jsonl");
        cfg.bank_source=Some("demo".into());
        cfg.demo=true;
        if !cfg.no_auth && cfg.pin.is_none(){cfg.pin=Some("demo".into());}
        if cfg.no_auth{cfg.pin=None;}
        let cfg=cfg.validate()?;
        hub_store::hubdb::private_dir(&cfg.data_dir).map_err(|e|e.to_string())?;
        for name in ["hub.sqlite","hub.sqlite-journal","hub.sqlite-wal","hub.sqlite-shm",
                     "passkeys.sqlite","passkeys.sqlite-journal","passkeys.sqlite-wal","passkeys.sqlite-shm"] {
            match std::fs::remove_file(cfg.data_dir.join(name)){Ok(())=>{},Err(e) if e.kind()==std::io::ErrorKind::NotFound=>{},Err(e)=>return Err(e.to_string())}
        }
        let counts=workers::fixture::build(cfg.money_db.to_str().ok_or("invalid bank path")?,crate::hub::today()?,&[7]).map_err(|e|e.to_string())?;
        let mut hub=crate::hub::Hub::open(cfg.clone())?;
        for mut bill in rebuild::bills::parse_list(include_str!("../demo/bills.csv")).map_err(|e|e.to_string())? {
            bill["source"]=json!("list");
            crate::writes::bills::add_bill(&mut hub,bill.as_object().ok_or("bad demo bill")?).map_err(|_|"cannot seed demo bills")?;
        }
        hub_store::hubdb::set_setting(&hub.hub,"paydays",&views::json::dumps_spaced(&json!({"cadence":"biweekly","anchor":counts.payday_anchor.iso(),"source":"calendar"}))).map_err(|e|e.to_string())?;
        hub.bump();
        let view=hub.data().map_err(|_|"cannot rebuild demo")?;
        let calls=serde_json::from_str(include_str!("../demo/categories.json")).map_err(|e|e.to_string())?;
        workers::classify::seed_fixture(&hub.hub,rebuild::py::arr(view.d.at("txns")),&calls).map_err(|e|e.to_string())?;
        drop(hub);
        if announce{println!("demo sign-in PIN: demo");}
        let port=args.get("port").map(|p|p.parse::<u16>().map_err(|_|"bad port")).transpose()?;
        crate::serve_config(cfg,crate::cli::ServeArgs{bind:args.get("bind").cloned(),port})
    })();
    match result{Ok(())=>0,Err(e)=>{eprintln!("{e}");1}}
}

fn migrate_command(argv:&[String])->i32 {
    let outcome=(||->Result<(),String>{
        let flags=argv[1..].iter().filter(|s|!["--status","--baseline"].contains(&s.as_str())).cloned().collect::<Vec<_>>();
        let args=parse(&flags,&["target"],false)?;
        let target=args.get("target").map(|s|s.parse::<i64>().map_err(|_|"--target requires an integer")).transpose()?;
        let inspect=argv.iter().any(|s|s=="--status");
        let baseline=argv.iter().any(|s|s=="--baseline");
        let cfg=Config::from_env()?;
        hub_store::config::check_private_dir(&cfg.data_dir)?;
        let db=cfg.hub_db();
        if !db.exists() && (inspect||baseline) {
            println!("app store {}: not found{}",db.display(),if inspect{"; nothing to report"}else{""});
            return if inspect{Ok(())}else{Err("no store to stamp".into())};
        }
        let held=if !inspect {
            hub_store::hubdb::private_dir(&cfg.data_dir).map_err(|e|e.to_string())?;
            Some(hub_store::heavylock::hold_file(&cfg.data_dir.join("hub.sqlite.lock"),true).map_err(|e|e.to_string())?)
        }else{None};
        let before=if db.exists(){hub_store::hubdb::status(&db)?}else{json!({"version":0,"pending":[]})};
        if inspect {
            println!("app store {}: schema v{} of v{}",db.display(),before.i("version"),before.i("head"));
            for row in before.at("pending").as_array().into_iter().flatten(){println!("pending v{} {}",row.i("version"),row.s("name"));}
            return Ok(());
        }
        let (_conn,saved)=platform::backup::upgrade(&cfg,target,baseline,true,held.as_ref().expect("mutation holds migration lock"))?;
        if let Some(copy)=saved {
            println!("backup {}{}",copy.display(),copy.metadata().ok().filter(|m|m.is_file()).map(|m|format!(" ({})",platform::size_text(m.len(), false))).unwrap_or_default());
        }
        let after=hub_store::hubdb::status(&db)?;
        if baseline {println!("app store {}: stamped as baseline v1",db.display());}
        let count=(after.i("version")-before.i("version")-i64::from(baseline)).max(0);
        if count>0 {println!("app store {}: migrated to v{} (ran {count})",db.display(),after.i("version"));}
        else {println!("app store {}: already at v{}",db.display(),after.i("version"));}
        Ok(())
    })();
    match outcome{Ok(())=>0,Err(e)=>{println!("STOP: {e}");1}}
}

pub fn help(argv:&[String])->Option<i32>{
    let word=|i:usize|argv.get(i).filter(|s|!s.starts_with('-')).map_or("",String::as_str);
    // `plainbook help` and `plainbook help backup` are the same as --help.
    let asked=word(0)=="help";
    if !asked&&(word(0)=="short"||!argv.iter().any(|s|s=="--help"||s=="-h")){return None;}
    let key=word(usize::from(asked));
    let help:serde_json::Value=serde_json::from_str(include_str!("public-cli-help.json")).expect("public help");
    if let Some(text)=help.get(key).and_then(serde_json::Value::as_str){print!("{text}");return Some(0);}
    if !asked{return None;}
    eprintln!("plainbook: unknown command '{key}'. Run plainbook --help for the list.");
    Some(2)
}

pub fn lease(argv: &[String]) -> Option<hub_store::heavylock::Held> {
    let command = argv.first()?.as_str();
    if ["restore", "serve", "fixture", "passwd-hash", "setup-code", "bank-key", "aliases"].contains(&command) {
        return None;
    }
    let result = Config::from_env().and_then(|cfg| {
        hub_store::config::check_private_dir(&cfg.data_dir)?;
        crate::hub::lease(&cfg)
    });
    match result {
        Ok(held) => Some(held),
        Err(error) => { eprintln!("{error}"); std::process::exit(1); }
    }
}

pub fn run(argv: &[String]) -> Option<i32> {
    let cmd = argv.first()?.as_str();
    if cmd == "trial-push" {
        if let Err(e) = Config::from_env().and_then(|cfg| if cfg.hub_db().is_file() { platform::backup::open_hub(&cfg).map(drop) } else { Ok(()) }) {
            eprintln!("{e}");
            return Some(1);
        }
        return Some(workers::trialpush::cli_app(&argv[1..]));
    }
    if cmd=="logos-fetch" {
        let result=(||->Result<(),String>{
            let flags=argv[1..].iter().filter(|s|!["--retry","--dry-run"].contains(&s.as_str())).cloned().collect::<Vec<_>>();
            let args=parse(&flags,&["max"],false)?;
            let max=args.get("max").map(|s|s.parse::<i64>().map_err(|_|"--max requires an integer")).transpose()?.unwrap_or(60);
            let hub=crate::hub::Hub::open(Config::from_env()?)?;
            let _files = hub_store::heavylock::hold(&hub.cfg.data_dir, true).map_err(|e|e.to_string())?;
            let view=hub.data().map_err(|_|"cannot rebuild merchant list")?;
            let result=platform::logos::run(rebuild::py::arr(view.d.at("txns")),&hub.cfg.data_dir,max,argv.iter().any(|s|s=="--retry"),argv.iter().any(|s|s=="--dry-run"),None,None)?;
            println!("logos-fetch {}",views::json::dumps_spaced(&result));Ok(())
        })();return Some(match result{Ok(())=>0,Err(e)=>{eprintln!("{e}");1}});
    }
    if cmd=="sessions" {
        if argv.len()!=2||argv[1]!="revoke-all" {eprintln!("usage: plainbook sessions revoke-all");return Some(2);}
        let result=(||->Result<usize,String>{
            let cfg=Config::from_env()?;
            let path=cfg.hub_db();
            if !path.exists(){return Ok(0);}
            let c=hub_store::hubdb::open(&path,false)?;
            crate::identity::revoke_all(&c,crate::auth::now_f() as i64)
        })();
        return Some(match result{Ok(n)=>{println!("ended {n} sign-in(s); every browser must sign in again");0},Err(e)=>{eprintln!("{e}");1}});
    }
    if cmd=="short" {return Some(crate::shorthand::run(&argv[1..]));}
    if cmd=="aliases" {return Some(if argv.len()==1 {crate::shorthand::aliases()}else{2});}
    if cmd=="classify" {
        if argv.len()!=1 {eprintln!("usage: plainbook classify");return Some(2);}
        let result=(||->Result<(),String>{
            let hub=crate::hub::Hub::open(Config::from_env()?)?;
            let view=hub.data().map_err(|_|"cannot profile merchants")?;
            let profile=workers::classify::profile(rebuild::py::arr(view.d.at("txns")));
            let inflow=profile.iter().filter(|p|p.inflow).count();
            println!("clusters={} spend={} inflow={inflow}",profile.len(),profile.len()-inflow);Ok(())
        })();
        return Some(match result{Ok(())=>0,Err(e)=>{eprintln!("{e}");1}});
    }
    if cmd=="demo" {return Some(demo_command(argv));}
    if cmd=="schedule" {return Some(crate::schedule_cli::run(argv));}
    if cmd=="migrate" {return Some(migrate_command(argv));}
    if cmd=="intake"{return Some(crate::intake_cli::run(argv));}
    if ["backup", "restore"].contains(&cmd) {
        return Some(backup_command(argv));
    }
    if cmd == "link" {
        return Some(link_command(argv));
    }
    if cmd == "bank-settings" {
        let [_, flag, kind] = argv else {
            eprintln!("usage: plainbook bank-settings --forget {{simplefin,plaid}}");
            return Some(2);
        };
        if flag != "--forget" || !platform::setup::KINDS.contains(&kind.as_str()) {
            eprintln!("usage: plainbook bank-settings --forget {{simplefin,plaid}}");
            return Some(2);
        }
        let result = Config::from_env().and_then(|cfg| platform::setup::forget(&cfg.money_db, kind));
        return Some(match result {
            Ok(true) => {
                println!("{kind}: the keys saved in the app are gone; set them up again in the app");
                0
            }
            Ok(false) => {
                println!("{kind}: no keys were saved in the app");
                0
            }
            Err(e) => {
                println!("STOP: {e}");
                1
            }
        });
    }
    if cmd == "sync" {
        return Some(sync_command(argv));
    }
    if cmd == "setup-code" {
        if argv.len() != 1 {
            eprintln!("usage: plainbook setup-code [-h]\nplainbook: error: unrecognized arguments");
            return Some(2);
        }
        return Some(crate::first_run::command());
    }
    if !["import-file", "bank-key", "bank-token", "passwd-hash"].contains(&cmd) {
        return None;
    }
    if argv[1..].iter().any(|a| a == "-h" || a == "--help") {
        println!("usage: plainbook {cmd} [options]");
        return Some(0);
    }
    if cmd == "bank-key" && argv.len() == 2 && argv[1] == "--show" {
        return Some(match platform::bank_key::load() {
            Ok(Some(key)) => {
                println!("{key}\nfingerprint {}; keep this copy somewhere safe, away from your backups", platform::bank_key::fingerprint(&key));
                0
            }
            Ok(None) => {
                println!("STOP: no bank key yet; start `plainbook sync --watch` once to make one");
                1
            }
            Err(e) => {
                println!("STOP: {e}");
                1
            }
        });
    }
    let parsed = match cmd {
        "bank-key" => parse(&argv[1..], &["out"], false),
        "bank-token" => parse(&argv[1..], &["item", "env", "institution-name"], false),
        "import-file" => parse(
            &argv[1..],
            &["format", "map", "preset", "account", "name", "currency"],
            true,
        ),
        _ => {
            if argv.len() == 1 {
                Ok(BTreeMap::new())
            } else {
                Err("unrecognized argument".into())
            }
        }
    };
    let args = match parsed {
        Ok(args) => args,
        Err(error) => {
            eprintln!("usage: plainbook {cmd} [options]\nplainbook: error: {error}");
            return Some(2);
        }
    };
    let required = match cmd {
        "bank-key" => &["out"][..],
        "bank-token" => &["item", "env"][..],
        "import-file" => &["path"][..],
        _ => &[][..],
    };
    if required.iter().any(|k| !args.contains_key(*k))
        || cmd == "bank-token"
            && args
                .get("env")
                .is_some_and(|s| !["sandbox", "production"].contains(&s.as_str()))
        || cmd == "import-file"
            && args
                .get("format")
                .is_some_and(|s| !["csv", "ofx", "qfx"].contains(&s.as_str()))
    {
        eprintln!("usage: plainbook {cmd} [options]\nplainbook: error: missing or invalid argument");
        return Some(2);
    }
    let result = (|| -> Result<(), String> {
        match cmd {
            "passwd-hash" => {
                if argv.len() != 1 {
                    return Err("passwd-hash takes no arguments".into());
                }
                let raw = stdin_secret(false)?;
                if unsafe { libc::isatty(0) } == 1 && stdin_secret(false)? != raw {
                    return Err("the passwords differ".into());
                }
                if raw.chars().count() < 8 {
                    return Err("the password must be at least 8 characters".into());
                }
                println!("{}", platform::credentials::verifier(&raw)?);
            }
            "bank-key" => {
                let path = args.get("out").ok_or("--out is required")?;
                platform::bank_key::refuse_inside(
                    std::path::Path::new(path),
                    &platform::bank_key::data_dir_from_env(),
                    "--out",
                )?;
                let key = platform::bank_key::write_new(std::path::Path::new(path))?;
                println!(
                    "bank key written to {path} (fingerprint {}); mount it as a secret into the sync process only, as MONEYHUB_BANK_KEY_FILE",
                    platform::bank_key::fingerprint(&key)
                );
            }
            "bank-token" => {
                let item = args.get("item").ok_or("--item is required")?;
                let env = args
                    .get("env")
                    .filter(|e| ["sandbox", "production"].contains(&e.as_str()))
                    .ok_or("--env must be sandbox or production")?;
                let cfg = Config::from_env()?;
                hub_store::config::check_private_dir(&cfg.data_dir)?;
                let raw = stdin_secret(true)?;
                if raw.is_empty() {
                    return Err("give the token on stdin (it is never echoed back)".into());
                }
                let cipher = TokenCipher::from_env()?;
                let store = Store::open(&cfg.money_db)?;
                let row: Option<(String, Option<String>)> = store
                    .db
                    .query_row(
                        "SELECT env,institution_name FROM items WHERE item_id=?",
                        [item],
                        |r| Ok((r.get(0)?, r.get(1)?)),
                    )
                    .ok();
                if let Some((old, _)) = row {
                    if old != *env {
                        return Err(format!(
                            "item {item} is already in the {old} env; pass --env {old}"
                        ));
                    }
                    store
                        .db
                        .execute(
                            "UPDATE items SET token_item=? WHERE item_id=?",
                            rusqlite::params![cipher.encrypt(&raw)?, item],
                        )
                        .map_err(|e| e.to_string())?;
                } else {
                    store.upsert_item(&json!({"item_id":item,"env":env,"token_item":cipher.encrypt(&raw)?,"institution_name":args.get("institution-name")}))?;
                }
                println!("item {item}: credential encrypted in the bank store (env {env})");
            }
            _ => {
                if !args.contains_key("path") {
                    return Err("a statement path is required".into());
                }
                let cfg = Config::from_env()?;
                hub_store::config::check_private_dir(&cfg.data_dir)?;
                let settings = Settings::from_options(&args)?;
                let counts = settings.sync(&cfg.money_db)?;
                let note = settings
                    .preset
                    .map(|p| format!(" preset={p} (unverified layout)"))
                    .unwrap_or_default();
                println!("import {}{note}", views::json::dumps_spaced(&counts));
            }
        }
        Ok(())
    })();
    Some(match result {
        Ok(()) => 0,
        Err(e) => {
            println!("STOP: {e}");
            1
        }
    })
}
