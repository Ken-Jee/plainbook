use std::{
    env, fs,
    path::{Path, PathBuf},
};
fn collect(root: &Path, dir: &Path, out: &mut Vec<(String, PathBuf)>) {
    for item in fs::read_dir(dir).expect("static directory") {
        let path = item.expect("static entry").path();
        if path.is_dir() {
            collect(root, &path, out);
        } else if path.is_file() {
            out.push((
                path.strip_prefix(root)
                    .unwrap()
                    .to_string_lossy()
                    .into_owned(),
                path,
            ));
        }
    }
}
fn main() {
    let root = Path::new(&env::var("CARGO_MANIFEST_DIR").unwrap())
        .join("../../../moneyhub_oss/static")
        .canonicalize()
        .expect("public static assets");
    println!("cargo:rerun-if-changed={}", root.display());
    let mut files = Vec::new();
    collect(&root, &root, &mut files);
    files.sort();
    let mut source = String::from("static EMBEDDED: &[(&str,&[u8])] = &[\n");
    for (name, path) in files {
        source.push_str(&format!(
            "({name:?},include_bytes!({:?})),\n",
            path.to_str().unwrap()
        ));
    }
    source.push_str("];\n");
    fs::write(
        Path::new(&env::var("OUT_DIR").unwrap()).join("assets.rs"),
        source,
    )
    .expect("asset manifest");
}
