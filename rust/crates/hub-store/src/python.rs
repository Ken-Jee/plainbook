use std::process::Command;

fn python() -> std::path::PathBuf {
    if let Some(p) = std::env::var_os("MONEYHUB_PYTHON") {
        return p.into();
    }
    std::env::var_os("PATH")
        .into_iter()
        .flat_map(|p| std::env::split_paths(&p).collect::<Vec<_>>())
        .map(|d| d.join("python3"))
        .find(|p| p.is_file())
        .unwrap_or_else(|| "/usr/bin/python3".into())
}

pub fn command(args: &[&str]) -> Command {
    let mut c = Command::new(python());
    c.arg("-m").arg("moneyhub").args(args);
    if let Ok(tree) = std::env::var("MONEYHUB_PYTHON_TREE") {
        c.current_dir(tree);
    }
    c
}
