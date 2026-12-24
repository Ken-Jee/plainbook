//! The `plainbook` program (also installed as `moneyhub`, its old name). Both binaries call [`main`].

mod agent;
#[cfg(target_env = "musl")]
mod alloc;
mod widgets;
mod assets;
mod auth;
mod first_run;
mod identity;
mod permission;
mod cli;
mod connections;
mod http;
mod hub;
mod logos;
mod oss_cli;
mod intake_cli;
mod oss_jobs;
mod schedule_cli;
mod shorthand;
mod passkey;
mod receipts;
mod upload;
mod file_upload;
mod writes;

use hub_store::config::Config;
use std::sync::{Arc, Mutex};

/// The name `--version` prints: the one the program was started as, so scripts that read
/// `moneyhub --version` (like older installers) keep working. Everything else says `plainbook`.
fn invoked_name(arg0: Option<&str>) -> &'static str {
    let base = arg0.and_then(|p| std::path::Path::new(p).file_stem()).and_then(|s| s.to_str()).unwrap_or("");
    if base == "moneyhub" { "moneyhub" } else { "plainbook" }
}

fn serve(args: cli::ServeArgs) -> Result<(), String> {
    std::panic::set_hook(Box::new(|_| {}));
    serve_config(Config::from_env()?,args)
}

/// The web process must never hold bank credentials; refuse to start when any are in its
/// environment, so a later web bug cannot expose them.
fn refuse_bank_env() -> Result<(), String> {
    let found = platform::child_env::bank_vars_present();
    if found.is_empty() {
        return Ok(());
    }
    Err(format!(
        "plainbook serve: refusing to start because bank credentials are in its environment ({}). \
         Give them to the sync process only (plainbook sync), never to the web app; see docs/bank-and-files.md.",
        found.join(", ")
    ))
}

fn serve_config(mut cfg:Config,args:cli::ServeArgs)->Result<(),String>{
    refuse_bank_env()?;
    if let Some(b) = args.bind.filter(|b| !b.is_empty()) {
        cfg.bind = b;
    }
    if let Some(p) = args.port.filter(|p| *p != 0) {
        cfg.port = p;
    }
    let cfg = cfg.validate()?;
    if cfg.password.as_deref() == Some("pick-a-long-passphrase") {
        return Err("plainbook serve: MONEYHUB_PASSWORD is the sample passphrase from the install guide; choose your own".into());
    }
    if cfg.no_auth {
        eprintln!("Plainbook: WARNING: sign-in is off (MONEYHUB_NO_AUTH=1). Anyone who can use this computer has full access. \
Only direct requests to localhost, 127.0.0.1 or [::1] are answered; requests through a proxy are refused.");
    } else if cfg.local_only() {
        eprintln!("Plainbook: WARNING: the PIN is shorter than 8 characters, so only direct requests to localhost, 127.0.0.1 or [::1] \
are answered. Set MONEYHUB_PASSWORD to reach Plainbook from another device or through a proxy.");
    }
    let hub = hub::Hub::open(cfg.clone())?;
    if cfg.agent_audit_days != 0 {
        match platform::agents::prune(&hub.hub, cfg.agent_audit_days) {
            Err(error) if error == platform::agents::BAD_CHAIN => eprintln!("{error}"),
            Err(error) => return Err(error),
            Ok(_) => (),
        }
    }
    let key = auth::load_key(&cfg.session_key()).map_err(|e| e.to_string())?;
    let assets = assets::Assets::load(&assets::dir()).map_err(|e| format!("static files: {e}"))?;
    let sessions = auth::Sessions::new(key, &cfg, hub.identity.clone())?;
    if sessions.mode() != "setup" {
        first_run::clear_code(&cfg.data_dir);
    }
    let app = Arc::new(http::App {
        sessions,
        limiter: auth::Limiter::new(6, 60.0),
        agent_limiter: auth::Limiter::new(cfg.agent_rate, 60.0),
        setup_limiter: auth::Limiter::new(10, 60.0),
        passkeys: passkey::Passkeys::new(&cfg)?,
        hub: Mutex::new(hub),
        assets,
        log: std::env::var_os("MONEYHUB_LOG").is_some(),
        cfg,
    });
    // glibc only: musl (the static release build) and macOS have no mallopt.
    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    unsafe { libc::mallopt(libc::M_ARENA_MAX, 2) };
    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .max_blocking_threads(16)
        .enable_all()
        .build()
        .map_err(|e| e.to_string())?;
    rt.block_on(async move {
        let addr = format!("{}:{}", app.cfg.bind, app.cfg.port);
        let listener = tokio::net::TcpListener::bind(&addr)
            .await
            .map_err(|e| format!("bind {addr}: {e}"))?;
        let local = listener.local_addr().map_err(|e| e.to_string())?;
        println!(
            "Plainbook listening on http://{local} (assets v{}, auth={})",
            app.assets.version, app.sessions.mode()
        );
        if app.sessions.mode() == "setup" {
            println!("{}", first_run::banner(&first_run::make_code(&app.cfg.data_dir)?));
        }
        let router = axum::Router::new().fallback(http::handle).with_state(app);
        axum::serve(
            listener,
            router.into_make_service_with_connect_info::<std::net::SocketAddr>(),
        )
        .with_graceful_shutdown(async {
            let mut term =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("signal");
            tokio::select! { _ = tokio::signal::ctrl_c() => {}, _ = term.recv() => {} }
        })
        .await
        .map_err(|e| e.to_string())
    })
}

pub fn main() {
    #[cfg(target_env = "musl")]
    alloc::settle();
    let argv: Vec<String> = std::env::args().skip(1).collect();
    if argv.iter().any(|arg| arg.contains("mha_")) {
        eprintln!(
            "plainbook: pass the agent token in MONEYHUB_AGENT_TOKEN or MONEYHUB_AGENT_TOKEN_FILE, never argv"
        );
        std::process::exit(2);
    }
    if let Some(name)=std::env::args().next().and_then(|p|std::path::Path::new(&p).file_name().map(|s|s.to_string_lossy().into_owned())).filter(|name|["bal","spent","due","subs","txn","cats","trial"].contains(&name.as_str())) {
        let mut args=vec![name];args.extend(argv);
        let _running = oss_cli::lease(&args);
        std::process::exit(shorthand::run(&args));
    }
    if matches!(argv.as_slice(), [flag] if flag == "--version" || flag == "-V") {
        println!("{} {}", invoked_name(std::env::args().next().as_deref()), env!("CARGO_PKG_VERSION"));
        return;
    }
    if let Some(code)=oss_cli::help(&argv){std::process::exit(code);}
    let _running = oss_cli::lease(&argv);
    if argv.first().map(String::as_str) == Some("mcp") {
        if argv.len() != 2 || argv[1] != "--stdio" {
            eprintln!("usage: plainbook mcp --stdio");
            std::process::exit(2);
        }
        if let Err(e) = agent::stdio() {
            eprintln!("{e}");
            std::process::exit(1);
        }
        return;
    }

    if argv.is_empty() {
        if let Err(e) = serve(cli::ServeArgs {
            bind: None,
            port: None,
        }) {
            eprintln!("{e}");
            std::process::exit(1);
        }
        return;
    }
    if let Some(code) = oss_cli::run(&argv) {
        std::process::exit(code);
    }
    if argv.first().map(String::as_str) == Some("serve") {
        match cli::serve_args(&argv[1..]) {
            Ok(args) => {
                if let Err(e) = serve(args) {
                    eprintln!("{e}");
                    std::process::exit(1);
                }
                return;
            }
            Err(code) => std::process::exit(code),
        }
    }
    if let Ok(cfg) = Config::from_env() {
        if !cfg.plugins.trim().is_empty() {
            let reserved: Vec<String> =
                serde_json::from_str(include_str!("../../platform/src/plugin-reserved.json"))
                    .expect("plugin reservations");
            if argv.first().is_some_and(|name| !reserved.contains(name)) {
                let mut host = platform::plugins::Host::start(
                    &cfg,
                    &reserved.iter().map(String::as_str).collect::<Vec<_>>(),
                );
                if let Some(name) = argv.first().filter(|name| host.contains("commands", name)) {
                    match host.call(
                        &serde_json::json!({"operation":"command","name":name,"args":&argv[1..]}),
                    ) {
                        Ok(result) => {
                            use std::io::Write;
                            let _ = std::io::stdout()
                                .write_all(result["stdout"].as_str().unwrap_or("").as_bytes());
                            let _ = std::io::stderr()
                                .write_all(result["stderr"].as_str().unwrap_or("").as_bytes());
                            let code = result["code"].as_i64().unwrap_or(0) as i32;
                            drop(host);
                            std::process::exit(code);
                        }
                        Err(error) => {
                            eprintln!("plugin command failed ({})", error.class);
                            drop(host);
                            std::process::exit(1);
                        }
                    }
                }
            }
        }
    }
    let public_help: serde_json::Value =
        serde_json::from_str(include_str!("public-cli-help.json")).expect("public help");
    if argv.first().is_some_and(|name| public_help.get(name).is_none()) {
        eprintln!("plainbook: unknown command '{}'. Run plainbook --help for the list.", argv[0]);
        std::process::exit(2);
    }
    std::process::exit(cli::main(argv));
}

#[cfg(test)]
mod name_tests {
    use super::invoked_name;

    #[test]
    fn version_names_the_command_that_was_typed() {
        assert_eq!(invoked_name(Some("/usr/local/bin/moneyhub")), "moneyhub");
        assert_eq!(invoked_name(Some("moneyhub.exe")), "moneyhub");
        assert_eq!(invoked_name(Some("/home/a/.local/share/plainbook/bin/plainbook")), "plainbook");
        assert_eq!(invoked_name(Some("plainbook")), "plainbook");
        assert_eq!(invoked_name(None), "plainbook");
    }
}
