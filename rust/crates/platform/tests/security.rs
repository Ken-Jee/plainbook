//! Child-process environment, plugin host limits, bank-key placement, link cleanup and intake
//! content checks. Everything that changes this process's environment runs in one test, in order,
//! because the environment is shared by every thread of the test binary.
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

fn scratch(name: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("plainbook-security-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

fn script(path: &Path, body: &str) {
    std::fs::write(path, format!("#!/bin/sh\n{body}")).unwrap();
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o755)).unwrap();
}

fn set(name: &str, value: &str) {
    unsafe { std::env::set_var(name, value) }
}

fn unset(name: &str) {
    unsafe { std::env::remove_var(name) }
}

fn config(data: &Path, plugins: &str) -> hub_store::config::Config {
    let mut cfg = hub_store::config::Config::from_env().unwrap();
    cfg.data_dir = data.to_path_buf();
    cfg.money_db = data.join("bank.sqlite");
    cfg.plugins = plugins.into();
    cfg
}

const FAKE_PLUGIN_HOST: &str = r#"printf '%s\n' "$@" > OUT/args
pwd > OUT/cwd
env > OUT/env
while IFS= read -r line; do
  case "$line" in
    *'"init"'*) echo '{"ok":{"describe":{"loaded":["fake"],"commands":["cmd"],"routes":["slow"],"parsers":[],"bill_templates":[],"errors":[]}}}';;
    *'"command"'*) sleep 2; echo '{"ok":{"code":0}}';;
    *) sleep 30;;
  esac
done
"#;

#[test]
fn child_programs_get_only_the_allow_listed_environment() {
    let dir = scratch("env");
    set("MONEYHUB_PASSWORD", "synthetic-sign-in-password");
    set("MONEYHUB_AGENT_TOKEN", "mha_synthetic");
    set("LANG", "C.UTF-8");
    set("PYTHONPATH", "/opt/synthetic-plugins");
    set("MONEYHUB_PASSWORD_FILE", "/run/secrets/synthetic");
    set("MONEYHUB_NOTIFY_WEBHOOK_URL", "https://hooks.invalid/synthetic-token");
    set("MONEYHUB_RECEIPTS", "1");
    for name in platform::child_env::BANK_VARS {
        unset(name);
        unset(&format!("{name}_FILE"));
    }

    // The shared allow-list.
    let mut command = std::process::Command::new("env");
    platform::child_env::restrict(&mut command, &[]);
    let seen = String::from_utf8(command.output().unwrap().stdout).unwrap();
    assert!(seen.contains("LANG=C.UTF-8") && seen.contains("PATH="), "{seen}");
    assert!(!seen.contains("MONEYHUB_") && !seen.contains("PYTHONPATH"), "{seen}");

    // Bank credential detection: a set value or _FILE form counts, an empty value does not.
    assert!(platform::child_env::bank_vars_present().is_empty());
    set("PLAID_SECRET_FILE", "/run/secrets/plaid");
    set("MONEYHUB_BANK_KEY", "");
    assert_eq!(platform::child_env::bank_vars_present(), ["PLAID_SECRET_FILE"]);
    unset("PLAID_SECRET_FILE");
    unset("MONEYHUB_BANK_KEY");

    // The plugin host: cleared environment, -P, run from /, a deadline per answer.
    let python = dir.join("fake-python");
    script(&python, &FAKE_PLUGIN_HOST.replace("OUT", dir.to_str().unwrap()));
    set("MONEYHUB_PLUGIN_PYTHON", python.to_str().unwrap());
    let data = dir.join("data");
    std::fs::create_dir_all(&data).unwrap();
    let mut host = platform::plugins::Host::start(&config(&data, "fake"), &[]);
    assert!(host.contains("routes", "slow"), "{}", host.describe());
    let env = std::fs::read_to_string(dir.join("env")).unwrap();
    for secret in ["MONEYHUB_PASSWORD", "MONEYHUB_AGENT_TOKEN", "MONEYHUB_NOTIFY_WEBHOOK_URL", "_FILE="] {
        assert!(!env.contains(secret), "{secret} reached the plugin host: {env}");
    }
    assert!(env.contains("PYTHONPATH=/opt/synthetic-plugins"), "{env}");
    assert!(env.contains("MONEYHUB_RECEIPTS=1"), "{env}");
    assert_eq!(std::fs::read_to_string(dir.join("cwd")).unwrap().trim(), "/");
    let args = std::fs::read_to_string(dir.join("args")).unwrap();
    assert_eq!(args.lines().collect::<Vec<_>>(), ["-u", "-P", "-m", "moneyhub_oss.plugin_host"]);

    host.deadline = Duration::from_secs(1);
    let started = Instant::now();
    let hung = host.call(&serde_json::json!({"operation":"route","name":"slow"}));
    assert!(hung.unwrap_err().message.contains("did not answer in time"));
    assert!(started.elapsed() < Duration::from_secs(10));
    let after = host.call(&serde_json::json!({"operation":"route","name":"slow"}));
    assert!(after.unwrap_err().message.contains("unavailable"));

    // Plugin commands run from the command line are not cut off by the deadline.
    let mut host = platform::plugins::Host::start(&config(&data, "fake"), &[]);
    host.deadline = Duration::from_millis(500);
    let done = host.call(&serde_json::json!({"operation":"command","name":"cmd","args":[]}));
    assert_eq!(done.unwrap()["code"], 0);
    drop(host);

    // A process holding bank credentials never loads plugins.
    set("PLAID_SECRET", "synthetic-plaid-secret");
    let host = platform::plugins::Host::start(&config(&data, "fake"), &[]);
    assert!(!host.contains("routes", "slow"));
    assert!(host.describe()["errors"][0].as_str().unwrap().contains("bank credentials"));
    unset("PLAID_SECRET");
    unset("MONEYHUB_PLUGIN_PYTHON");
    unset("MONEYHUB_PASSWORD_FILE");
    unset("MONEYHUB_NOTIFY_WEBHOOK_URL");

    // OCR: cleared environment, and only real images reach the program.
    let tesseract = dir.join("fake-tesseract");
    script(&tesseract, "env\n");
    set("MONEYHUB_OCR", "1");
    let backend = platform::intake::ocr::Backend {
        binary: tesseract.to_str().unwrap().into(),
        timeout: Duration::from_secs(10),
        max_output: 64 * 1024,
    };
    let photo = dir.join("photo.jpg");
    std::fs::write(&photo, b"\xff\xd8\xff\xe0synthetic").unwrap();
    let seen = backend.text(&photo).unwrap();
    assert!(seen.contains("PATH=") && !seen.contains("MONEYHUB_"), "{seen}");
    let fake = dir.join("fake.jpg");
    std::fs::write(&fake, b"#!/bin/sh\necho not an image\n").unwrap();
    assert!(backend.text(&fake).unwrap_err().to_string().contains("not a PNG, JPEG, HEIC or PDF"));
    unset("MONEYHUB_OCR");

    // A finished link's Plaid one-time token is removed when the worker starts.
    let link = data.join("link");
    std::fs::create_dir_all(&link).unwrap();
    std::fs::write(link.join("result.json"), br#"{"id":"lr_old","public_token":"public-sandbox-x"}"#).unwrap();
    std::fs::write(link.join("exit.json"), br#"{"id":"lr_old"}"#).unwrap();
    platform::link_job::Worker::new(config(&data, "")).unwrap();
    assert!(!link.join("result.json").exists() && !link.join("exit.json").exists());

    // MONEYHUB_BANK_KEY_FILE inside the data folder (directly or through a link) is refused.
    let key = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=";
    let outside = dir.join("outside");
    std::fs::create_dir_all(&outside).unwrap();
    std::os::unix::fs::symlink(&data, dir.join("data-link")).unwrap();
    set("MONEYHUB_DATA_DIR", data.to_str().unwrap());
    for place in [data.join("bank.key"), dir.join("data-link/linked.key"), outside.join("bank.key")] {
        std::fs::write(&place, format!("{key}\n")).unwrap();
        std::fs::set_permissions(&place, std::fs::Permissions::from_mode(0o600)).unwrap();
        set("MONEYHUB_BANK_KEY_FILE", place.to_str().unwrap());
        let opened = platform::credentials::TokenCipher::from_env();
        if place.starts_with(&outside) {
            assert!(opened.is_ok());
        } else {
            assert!(opened.err().unwrap().contains("inside the data folder"), "{place:?}");
        }
    }
    unset("MONEYHUB_BANK_KEY_FILE");
    unset("MONEYHUB_DATA_DIR");
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn bank_key_paths_inside_the_data_folder_are_refused() {
    let dir = scratch("paths");
    let data = dir.join("data");
    std::fs::create_dir_all(data.join("sub")).unwrap();
    std::os::unix::fs::symlink(&data, dir.join("alias")).unwrap();
    let refuse = |p: PathBuf| platform::bank_key::refuse_inside(&p, &data, "--out");
    assert!(refuse(data.join("bank.key")).is_err());
    assert!(refuse(data.join("sub/new/bank.key")).is_err());
    assert!(refuse(dir.join("alias/bank.key")).is_err());
    assert!(refuse(data.join("../data/bank.key")).is_err());
    assert!(refuse(dir.join("bank.key")).is_ok());
    assert!(refuse(dir.join("data-other/bank.key")).is_ok());
    std::fs::remove_dir_all(&dir).unwrap();
}

#[test]
fn image_files_must_start_like_the_image_they_claim_to_be() {
    use platform::intake::catalog::{Limits, validate};
    let limits = Limits::default();
    assert_eq!(validate(b"\xff\xd8\xff\xe0photo", "receipt.jpg", &limits).unwrap(), "image/jpeg");
    assert_eq!(validate(b"\x89PNG\r\n\x1a\nphoto", "receipt.PNG", &limits).unwrap(), "image/png");
    assert!(validate(b"\0\0\0\x18ftypheic\0\0", "receipt.heic", &limits).is_ok());
    for (bytes, name) in [
        (&b"#!/bin/sh\n"[..], "receipt.jpg"),
        (b"\xff\xd8\xff\xe0photo", "receipt.png"),
        (b"\0\0\0\x18ftypmp42\0\0", "receipt.heic"),
        (b"", "receipt.jpeg"),
    ] {
        let refused = validate(bytes, name, &limits).unwrap_err().to_string();
        assert!(refused.contains("not the image its name says"), "{name}: {refused}");
    }
}

#[test]
fn a_pdf_full_of_stream_markers_is_refused_quickly() {
    // Every marker sits behind a long run of '>' with no '<<', the costliest backward scan.
    let mut pdf = b"%PDF-1.4\n".to_vec();
    pdf.extend(vec![b'>'; 4096]);
    for _ in 0..30_000 {
        pdf.extend_from_slice(b">>stream");
    }
    let started = Instant::now();
    let refused = platform::intake::pdf::text(&pdf, 500).unwrap_err().to_string();
    assert!(refused.contains("stream markers"), "{refused}");
    assert!(started.elapsed() < Duration::from_secs(30));
}

#[test]
fn bank_and_logo_fetches_refuse_non_public_addresses() {
    use platform::net::public_ip;
    for private in ["127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
        "0.0.0.0", "::1", "fe80::1", "fd00::1", "::ffff:192.168.1.1", "224.0.0.1"] {
        assert!(!public_ip(private.parse().unwrap()), "{private}");
    }
    for public in ["93.184.216.34", "1.1.1.1", "2606:4700:4700::1111"] {
        assert!(public_ip(public.parse().unwrap()), "{public}");
    }
    // A name or literal that resolves only to private addresses is never connected to.
    let config = ureq::Agent::config_builder().http_status_as_error(false).build();
    let agent = platform::net::public_agent(config, false);
    let refused = agent.get("http://127.0.0.1:9/").call().unwrap_err();
    assert!(matches!(refused, ureq::Error::HostNotFound), "{refused:?}");
}

fn backup_with(dir: &Path, manifest: &[u8], entries: &[(&str, Vec<u8>)]) -> PathBuf {
    let path = dir.join("crafted.tar.gz");
    let gz = flate2::write::GzEncoder::new(std::fs::File::create(&path).unwrap(), flate2::Compression::fast());
    let mut tar = tar::Builder::new(gz);
    for (name, bytes) in std::iter::once(&("manifest.json", manifest.to_vec())).chain(entries) {
        let mut header = tar::Header::new_gnu();
        header.set_size(bytes.len() as u64);
        header.set_mode(0o600);
        header.set_cksum();
        tar.append_data(&mut header, name, &bytes[..]).unwrap();
    }
    tar.into_inner().unwrap().finish().unwrap();
    path
}

#[test]
fn a_crafted_backup_cannot_exhaust_memory_or_disk() {
    let dir = scratch("restore");
    let data = dir.join("data");
    // A manifest beyond 16 MB is refused before it is read.
    let huge = backup_with(&dir, &vec![b' '; 16 * 1024 * 1024 + 1], &[]);
    let refused = platform::backup::restore(&huge, &data, false, true).unwrap_err();
    assert!(refused.contains("manifest is too large"), "{refused}");
    // An entry longer than the size its manifest declares is refused while copying.
    let body = vec![b'x'; 64 * 1024];
    let manifest = serde_json::json!({"format":1,"checkpoint":"database-only",
        "files":[{"name":"bill-statements.jsonl","bytes":5,"sha256":"00"}]});
    let crafted = backup_with(&dir, manifest.to_string().as_bytes(), &[("bill-statements.jsonl", body)]);
    let refused = platform::backup::restore(&crafted, &data, false, true).unwrap_err();
    assert!(refused.contains("does not match the manifest"), "{refused}");
    // A manifest that declares more than the free temporary space is refused up front.
    let manifest = serde_json::json!({"format":1,"checkpoint":"database-only",
        "files":[{"name":"bill-statements.jsonl","bytes":u64::MAX / 2,"sha256":"00"}]});
    let greedy = backup_with(&dir, manifest.to_string().as_bytes(), &[("bill-statements.jsonl", vec![b'x'])]);
    let refused = platform::backup::restore(&greedy, &data, false, true).unwrap_err();
    assert!(refused.contains("temporary space"), "{refused}");
    std::fs::remove_dir_all(&dir).unwrap();
}
