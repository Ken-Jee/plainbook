//! What a child program (the plugin host, the OCR program) and the web process may see of the
//! environment. Children start with a cleared environment plus a short allow-list, so the sign-in
//! password, the bank key and the Plaid or SimpleFIN secrets never reach them.
use std::process::Command;

/// Passed to every child when set: enough to find programs, a home folder, the locale and the clock.
pub const BASE: &[&str] = &["PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR"];

/// Bank credentials. Only the sync process (`sync`, `link`, `schedule --jobs sync`,
/// `bank-token`) may hold these; each also has a `NAME_FILE` form.
pub const BANK_VARS: &[&str] = &[
    "MONEYHUB_BANK_KEY",
    "PLAID_CLIENT_ID",
    "PLAID_SECRET",
    "MONEYHUB_SIMPLEFIN_ACCESS_URL",
    "MONEYHUB_SIMPLEFIN_SETUP_TOKEN",
];

/// Clears `command`'s environment and copies back only `BASE` plus `extra` from this process.
pub fn restrict<'a>(command: &'a mut Command, extra: &[&str]) -> &'a mut Command {
    command.env_clear();
    for name in BASE.iter().chain(extra) {
        if let Some(value) = std::env::var_os(name) {
            command.env(name, value);
        }
    }
    command
}

/// The bank credential variables (or their `_FILE` forms) set to a non-empty value here.
pub fn bank_vars_present() -> Vec<String> {
    BANK_VARS
        .iter()
        .flat_map(|name| [name.to_string(), format!("{name}_FILE")])
        .filter(|name| std::env::var_os(name).is_some_and(|v| !v.is_empty()))
        .collect()
}
