//! `plainbook` is the program's name; `moneyhub`, its old name, keeps working for existing scripts.
use std::os::unix::fs::PermissionsExt;
use std::process::Command;

fn run(bin: &str, args: &[&str]) -> (String, String) {
    let dir = std::env::temp_dir().join(format!("plainbook-names-{}", std::process::id()));
    std::fs::create_dir_all(dir.join("data")).unwrap();
    std::fs::set_permissions(dir.join("data"), std::fs::Permissions::from_mode(0o700)).unwrap();
    let out = Command::new(bin)
        .args(args)
        .env_clear()
        .env("HOME", &dir)
        .env("MONEYHUB_DATA_DIR", dir.join("data"))
        .current_dir(&dir)
        .output()
        .expect("run");
    (String::from_utf8_lossy(&out.stdout).into_owned(), String::from_utf8_lossy(&out.stderr).into_owned())
}

#[test]
fn version_says_the_name_that_was_typed() {
    let v = env!("CARGO_PKG_VERSION");
    assert_eq!(run(env!("CARGO_BIN_EXE_plainbook"), &["--version"]).0, format!("plainbook {v}\n"));
    assert_eq!(run(env!("CARGO_BIN_EXE_moneyhub"), &["--version"]).0, format!("moneyhub {v}\n"));
}

#[test]
fn help_says_plainbook_under_both_names() {
    for bin in [env!("CARGO_BIN_EXE_plainbook"), env!("CARGO_BIN_EXE_moneyhub")] {
        let (out, _) = run(bin, &["--help"]);
        assert!(out.starts_with("usage: plainbook [-h]"), "{out}");
        assert!(!out.contains("moneyhub"), "{out}");
        let (out, _) = run(bin, &["backup", "--help"]);
        assert!(out.starts_with("usage: plainbook backup"), "{out}");
        let (_, err) = run(bin, &["no-such-command"]);
        assert_eq!(err, "plainbook: unknown command 'no-such-command'\n");
    }
}
