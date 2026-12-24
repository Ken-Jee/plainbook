//! `plainbook push-key --generate` makes a key for phone alerts with nothing but the installed program.
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::process::Command;

fn run(home: &Path, args: &[&str], env: &[(&str, &str)]) -> (i32, String, String) {
    let out = Command::new(env!("CARGO_BIN_EXE_plainbook"))
        .arg("push-key")
        .args(args)
        .env_clear()
        .env("HOME", home)
        .env("MONEYHUB_DATA_DIR", home.join("data"))
        .envs(env.iter().copied())
        .output()
        .expect("run");
    let text = |b: &[u8]| String::from_utf8_lossy(b).into_owned();
    (out.status.code().unwrap_or(-1), text(&out.stdout), text(&out.stderr))
}

#[test]
fn generate_makes_a_working_key_and_never_a_second_one() {
    let home = std::env::temp_dir().join(format!("plainbook-push-key-{}", std::process::id()));
    std::fs::create_dir_all(&home).unwrap();
    let (code, out, err) = run(&home, &["--generate"], &[]);
    assert_eq!(code, 0, "{err}");
    let lines: Vec<&str> = out.lines().filter(|l| !l.is_empty() && !l.starts_with('#')).collect();
    assert_eq!(lines.len(), 2, "{out}");
    assert_eq!(lines[0], "MONEYHUB_NOTIFIER=webpush");
    let key = lines[1].strip_prefix("MONEYHUB_VAPID_KEY=").expect("the key line");
    let public = || std::fs::read_to_string(home.join("data/vapid-public.txt")).unwrap();
    let first = public();
    assert_eq!(first.trim(), workers::webpush::public_from_private(key).unwrap());
    assert!(!err.contains(key), "the key is said once, on stdout");
    assert!(err.contains("plainbook restart"), "{err}");
    assert!(!err.contains("replaces"), "{err}");
    let other = home.join("other");
    let (code, _, err) = run(&other, &["--generate"], &[("MONEYHUB_NOTIFIER", "webhook")]);
    assert!(code == 0 && err.contains("replaces MONEYHUB_NOTIFIER=webhook"), "{err}");
    // A settings file on a full disk.
    #[cfg(target_os = "linux")]
    {
        let full = std::fs::OpenOptions::new().write(true).open("/dev/full").unwrap();
        let out = Command::new(env!("CARGO_BIN_EXE_plainbook")).args(["push-key", "--generate"]).env_clear().env("HOME", &home)
            .env("MONEYHUB_DATA_DIR", home.join("full")).stdout(full).output().unwrap();
        assert!(out.status.code() == Some(1) && String::from_utf8_lossy(&out.stderr).starts_with("STOP: could not write the key"));
    }
    // A second key would silence every phone that already turned notifications on.
    for env in [vec![], vec![("MONEYHUB_VAPID_KEY", key)]] {
        let (code, out, err) = run(&home, &["--generate"], &env);
        assert_eq!((code, out.as_str()), (1, ""), "nothing may be added to the settings file");
        assert!(err.starts_with("STOP: "), "{err}");
    }
    assert_eq!(public(), first);
    // The key can also come from a private file, as the settings say.
    let file = home.join("push.key");
    std::fs::write(&file, key).unwrap();
    std::fs::set_permissions(&file, std::fs::Permissions::from_mode(0o600)).unwrap();
    std::fs::remove_file(home.join("data/vapid-public.txt")).unwrap();
    let (code, out, err) = run(&home, &["--write-public"], &[("MONEYHUB_VAPID_KEY_FILE", file.to_str().unwrap())]);
    assert_eq!(code, 0, "{out}{err}");
    assert_eq!(public(), first);
    std::fs::remove_dir_all(&home).unwrap();
}
