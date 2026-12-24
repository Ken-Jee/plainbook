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
        assert_eq!(err, "plainbook: unknown command 'no-such-command'. Run plainbook --help for the list.\n");
        assert_eq!(run(bin, &["help", "no-such-command"]).1, err);
        for sub in ["short", "restore", "intake"] {
            assert!(run(bin, &["help", sub]).0.starts_with(&format!("usage: plainbook {sub}")), "help {sub}");
        }
        assert_eq!(run(bin, &["help"]).0, run(bin, &["--help"]).0);
        assert_eq!(run(bin, &["help", "backup"]).0, run(bin, &["backup", "--help"]).0);
    }
}

#[test]
fn a_file_that_is_missing_or_refused_is_named() {
    let bin = env!("CARGO_BIN_EXE_plainbook");
    let (out, err) = run(bin, &["intake", "no-such.csv", "photo.bin"]);
    assert!(out.contains("refused=2"), "{out}");
    assert_eq!(err.lines().next(), Some("STOP: no-such.csv: No such file or directory"), "{err}");
    let (out, err) = run(bin, &["import-file", "no-such.csv", "--account", "checking"]);
    assert_eq!(out + &err, "STOP: file: the import file no-such.csv does not exist\n");
    let dir = std::env::temp_dir().join(format!("plainbook-names-{}", std::process::id()));
    std::fs::write(dir.join("notes.bin"), "x").unwrap();
    std::fs::write(dir.join("junk.csv"), "hello\n").unwrap();
    std::fs::write(dir.join("bank.csv"), "Day,What,Sum\n2030-06-01,Made-up Shop,-4.50\n").unwrap();
    for turn in ["first", "second"] {
        let (out, _) = run(bin, &["intake", "bank.csv", "--account", "checking", "--preset", "signed-amount"]);
        assert!(out.contains("intake: bank.csv failed: SourceError: file: the CSV has no date column named 'Posting Date'\n"), "{turn}: {out}");
    }
    let (out, err) = run(bin, &["intake", "notes.bin", "junk.csv", "--account", "checking"]);
    assert!(err.starts_with("STOP: notes.bin: .bin is not allowed"), "{err}");
    assert!(out.contains("intake: junk.csv unsupported: no layout Plainbook knows fits this file\n"), "{out}");
}
