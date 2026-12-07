
use workers::*;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let Some((cmd, rest)) = args.split_first() else {
        std::process::exit(usage("", "the following arguments are required: cmd"));
    };
    let _running = if ["push-run", "push-key", "trial-push", "import-statements"].contains(&cmd.as_str()) {
        let result = app::Cfg::from_env().and_then(|cfg| {
            app::check_private_dir(&cfg.data_dir)?;
            hub_store::hubdb::private_dir(&cfg.data_dir).map_err(|error| error.to_string())?;
            hub_store::heavylock::running(&cfg.data_dir).map_err(|error| error.to_string())
        });
        match result {
            Ok(held) => Some(held),
            Err(error) => { eprintln!("{error}"); std::process::exit(1); }
        }
    } else { None };
    let code = match cmd.as_str() {
        "push-run" => notify::cli(rest),
        "push-key" => notify::push_key_cli(rest),
        "trial-push" => trialpush::cli(rest),
        "import-statements" => statements::cli(rest),
        "fixture" => fixture::cli(rest),
        other => usage("", &format!("argument cmd: invalid choice: '{other}'")),
    };
    std::process::exit(code);
}
