use bytes::Bytes;
use flate2::{Compression, write::GzEncoder};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::io::Write;
use std::path::{Path, PathBuf};

include!(concat!(env!("OUT_DIR"),"/assets.rs"));

pub const PUBLIC_PATHS: [&str; 20] = ["/", "/index.html", "/manifest.webmanifest", "/sw.js", "/tokens.css", "/app.css", "/app.js", "/session.js",
    "/charts.css", "/charts.js", "/catsearch.js", "/seal.js", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png", "/favicon.ico",
    "/agents.html", "/agents.js", "/connect.js", "/fonts/Inter-latin-var.woff2"];

pub struct Asset {
    pub body: Bytes,
    pub gzip: Option<Bytes>,
    pub ctype: &'static str,
}

pub struct Assets {
    pub version: String,
    pub files: HashMap<String, Asset>,
    pub connect: Option<Vec<u8>>,
}

pub fn file_name(path: &str) -> &str {
    match path {
        "/" => "index.html",
        "/favicon.ico" => "icon-192.png",
        p => p.trim_start_matches('/'),
    }
}

fn ctype(name: &str) -> &'static str {
    match Path::new(name).extension().and_then(|e| e.to_str()).unwrap_or("") {
        "html" => "text/html; charset=utf-8",
        "css" => "text/css; charset=utf-8",
        "js" => "text/javascript; charset=utf-8",
        "webmanifest" => "application/manifest+json",
        "png" | "ico" => "image/png",
        "svg" => "image/svg+xml",
        "woff2" => "font/woff2",
        _ => "application/octet-stream",
    }
}

fn gzip(body: &[u8]) -> Bytes {
    let mut e = GzEncoder::new(Vec::new(), Compression::best());
    e.write_all(body).expect("in memory");
    e.finish().expect("in memory").into()
}

pub fn dir() -> PathBuf {
    std::env::var_os("MONEYHUB_STATIC")
        .map_or_else(PathBuf::new, PathBuf::from)
}

fn version(dir: &Path) -> std::io::Result<String> {
    let mut names: Vec<PathBuf> = std::fs::read_dir(dir)?.filter_map(|e| e.ok().map(|e| e.path())).collect();
    names.sort();
    let mut h = Sha256::new();
    for p in names {
        let text = matches!(p.extension().and_then(|e| e.to_str()), Some("html" | "css" | "js" | "webmanifest"));
        if p.is_file() && text {
            h.update(p.file_name().unwrap_or_default().as_encoded_bytes());
            h.update(std::fs::read(&p)?);
        }
    }
    Ok(crate::auth::hex(&h.finalize())[..10].to_string())
}

impl Assets {
    pub fn load(dir: &Path) -> std::io::Result<Assets> {
        let embedded=dir.as_os_str().is_empty();
        let version = if embedded {
            let mut h=Sha256::new();
            for &(name,bytes) in EMBEDDED{
                if !name.contains('/') && matches!(Path::new(name).extension().and_then(|e|e.to_str()),Some("html"|"css"|"js"|"webmanifest")){h.update(name.as_bytes());h.update(bytes);}
            }
            crate::auth::hex(&h.finalize())[..10].to_string()
        }else{version(dir)?};
        let read=|name:&str|->Option<Vec<u8>>{if embedded{EMBEDDED.iter().find(|(n,_)|*n==name).map(|(_,b)|b.to_vec())}else{std::fs::read(dir.join(name)).ok()}};
        let stamp = |name: &str, b: Vec<u8>| {
            if matches!(name, "index.html" | "sw.js" | "connect.html" | "agents.html") {
                String::from_utf8_lossy(&b).replace("__VERSION__", &version).into_bytes()
            } else {
                b
            }
        };
        let mut files = HashMap::new();
        for p in PUBLIC_PATHS {
            let name = file_name(p);
            let Some(b) = read(name) else { continue };
            let ct = ctype(name);
            let body = stamp(name, b);
            let compress = ct.starts_with("text/") || ct.starts_with("application/manifest");
            files.insert(name.to_string(), Asset { gzip: compress.then(|| gzip(&body)), body: body.into(), ctype: ct });
        }
        let connect = read("connect.html").map(|b| stamp("connect.html", b));
        Ok(Assets { version, files, connect })
    }
}
