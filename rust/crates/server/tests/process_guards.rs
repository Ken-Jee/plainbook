//! Start-up refusals of the moneyhub binary: bank credentials in the web process, the sample
//! password, a bank key written into the data folder, and a plain-HTTP link page on the network.
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("plainbook-guards-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("data")).unwrap();
    dir
}

fn moneyhub(dir: &Path, env: &[(&str, &str)], args: &[&str]) -> Output {
    let mut command = Command::new(env!("CARGO_BIN_EXE_moneyhub"));
    command
        .env_clear()
        .env("PATH", std::env::var_os("PATH").unwrap_or_default())
        .env("HOME", dir)
        .env("MONEYHUB_DATA_DIR", dir.join("data"))
        .current_dir(dir)
        .args(args);
    for (k, v) in env {
        command.env(k, v);
    }
    command.output().unwrap()
}

fn text(out: &Output) -> String {
    format!("{}{}", String::from_utf8_lossy(&out.stdout), String::from_utf8_lossy(&out.stderr))
}

#[test]
fn serve_refuses_bank_credentials_in_its_environment() {
    let dir = scratch("serve");
    let base = [("MONEYHUB_NO_AUTH", "1"), ("MONEYHUB_BIND", "127.0.0.1"), ("MONEYHUB_PORT", "1")];
    for name in [
        "MONEYHUB_BANK_KEY",
        "MONEYHUB_BANK_KEY_FILE",
        "PLAID_SECRET",
        "PLAID_SECRET_FILE",
        "PLAID_CLIENT_ID",
        "MONEYHUB_SIMPLEFIN_ACCESS_URL",
        "MONEYHUB_SIMPLEFIN_SETUP_TOKEN_FILE",
    ] {
        let mut env = base.to_vec();
        env.push((name, "synthetic"));
        let out = moneyhub(&dir, &env, &["serve"]);
        assert_eq!(out.status.code(), Some(1), "{name}: {}", text(&out));
        let said = text(&out);
        assert!(said.contains("refusing to start") && said.contains(name), "{said}");
    }
    // The demo is a web process too.
    let out = moneyhub(&dir, &[("PLAID_SECRET", "synthetic")], &["demo", "--port", "1"]);
    assert!(text(&out).contains("refusing to start"), "{}", text(&out));
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn serve_refuses_the_sample_password_from_the_install_guide() {
    let dir = scratch("sample");
    let out = moneyhub(
        &dir,
        &[("MONEYHUB_PASSWORD", "pick-a-long-passphrase"), ("MONEYHUB_PORT", "1")],
        &["serve"],
    );
    assert_eq!(out.status.code(), Some(1));
    assert!(text(&out).contains("sample passphrase"), "{}", text(&out));
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn bank_key_is_never_written_into_the_data_folder() {
    let dir = scratch("bank-key");
    std::os::unix::fs::symlink(dir.join("data"), dir.join("alias")).unwrap();
    for target in ["data/bank.key", "alias/bank.key"] {
        let out = moneyhub(&dir, &[], &["bank-key", "--out", target]);
        assert_ne!(out.status.code(), Some(0), "{target}");
        assert!(text(&out).contains("inside the data folder"), "{}", text(&out));
        assert!(!dir.join(target).exists());
    }
    // The container's working folder is the data folder: a bare name lands there.
    let mut command = Command::new(env!("CARGO_BIN_EXE_moneyhub"));
    let out = command
        .env_clear()
        .env("PATH", std::env::var_os("PATH").unwrap_or_default())
        .env("MONEYHUB_DATA_DIR", dir.join("data"))
        .current_dir(dir.join("data"))
        .args(["bank-key", "--out", "bank.key"])
        .output()
        .unwrap();
    assert!(text(&out).contains("inside the data folder"), "{}", text(&out));
    let out = moneyhub(&dir, &[], &["bank-key", "--out", "bank.key"]);
    assert_eq!(out.status.code(), Some(0), "{}", text(&out));
    let mode = std::fs::metadata(dir.join("bank.key")).unwrap().permissions().mode();
    assert_eq!(mode & 0o777, 0o600);
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn the_link_page_stays_on_loopback_unless_asked() {
    let dir = scratch("link");
    let out = moneyhub(&dir, &[], &["link", "--page", "--bind", "192.168.1.10"]);
    assert_eq!(out.status.code(), Some(1));
    let said = text(&out);
    assert!(said.contains("loopback only") && said.contains("--lan"), "{said}");
    // On loopback the page check passes and the worker finds no request to finish.
    let out = moneyhub(&dir, &[], &["link", "--page", "--bind", "127.0.0.1"]);
    assert_eq!(out.status.code(), Some(0), "{}", text(&out));
    std::fs::remove_dir_all(&dir).unwrap();
}
