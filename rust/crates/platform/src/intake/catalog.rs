use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    fs,
    io::{Cursor, Read, Write},
    os::unix::fs::{OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
};

#[derive(Debug)]
pub struct Error {
    pub class: String,
    pub message: String,
}
impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}
impl std::error::Error for Error {}
pub type Result<T> = std::result::Result<T, Error>;
pub fn error(class: impl Into<String>, message: impl Into<String>) -> Error {
    Error {
        class: class.into(),
        message: message.into(),
    }
}
fn io(e: impl std::fmt::Display) -> Error {
    error("IntakeError", e.to_string())
}
fn malformed(e: impl std::fmt::Display) -> Error {
    error(
        "UnsafeArchive",
        format!(
            "intake: the zip is malformed: {}",
            e.to_string().chars().take(120).collect::<String>()
        ),
    )
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct Limits {
    pub max_bytes: u64,
    pub max_pdf_pages: usize,
    pub max_zip_entries: usize,
    pub max_zip_bytes: u64,
    pub max_ratio: f64,
}
impl Default for Limits {
    fn default() -> Self {
        Self {
            max_bytes: 25 * 1024 * 1024,
            max_pdf_pages: 500,
            max_zip_entries: 500,
            max_zip_bytes: 100 * 1024 * 1024,
            max_ratio: 100.0,
        }
    }
}
pub fn secure_dir(path: &Path) -> Result<()> {
    fs::create_dir_all(path).map_err(io)?;
    fs::set_permissions(path, fs::Permissions::from_mode(0o700)).map_err(io)
}
pub fn read(path: &Path, max: u64) -> Result<Vec<u8>> {
    let file = fs::OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NONBLOCK | libc::O_CLOEXEC)
        .open(path)
        .map_err(io)?;
    if !file.metadata().map_err(io)?.is_file() {
        return Err(error(
            "UnsupportedFile",
            "intake: the source is not a regular file",
        ));
    }
    let mut bytes = vec![];
    file.take(max.saturating_add(1))
        .read_to_end(&mut bytes)
        .map_err(io)?;
    check_size(bytes.len() as u64, max)?;
    Ok(bytes)
}
fn check_size(size: u64, max: u64) -> Result<()> {
    if size > max {
        Err(error(
            "LimitExceeded",
            format!("intake: the file is larger than {}", crate::size_text(max, false)),
        ))
    } else {
        Ok(())
    }
}
pub fn mime(name: &str) -> Result<(&'static str, String)> {
    let name = Path::new(name)
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .trim();
    if name.is_empty() {
        return Err(error(
            "UnsupportedFile",
            "intake: the original name is empty",
        ));
    }
    let ext = Path::new(name)
        .extension()
        .and_then(|s| s.to_str())
        .unwrap_or("")
        .to_lowercase();
    let mime = match ext.as_str() {
        "csv" => "text/csv",
        "ofx" => "application/x-ofx",
        "qfx" => "application/x-qfx",
        "pdf" => "application/pdf",
        "png" => "image/png",
        "jpg" | "jpeg" => "image/jpeg",
        "heic" => "image/heic",
        "zip" => "application/zip",
        "txt" => "text/plain",
        _ => {
            return Err(error(
                "UnsupportedFile",
                format!(
                    "intake: {} is not allowed; use one of csv, heic, jpeg, jpg, ofx, pdf, png, qfx, txt, zip",
                    if ext.is_empty() {
                        "no extension".into()
                    } else {
                        format!(".{ext}")
                    }
                ),
            ));
        }
    };
    Ok((mime, ext))
}
pub fn pdf_pages(bytes: &[u8]) -> usize {
    let re = regex::bytes::Regex::new(r"(?-u:/Type\s*/Page)").unwrap();
    re.find_iter(bytes)
        .filter(|m| bytes.get(m.end()).is_none_or(|c| !c.is_ascii_alphabetic()))
        .count()
}
fn zip_info<'a>(bytes: &'a [u8], limits: &Limits) -> Result<zip::ZipArchive<Cursor<&'a [u8]>>> {
    let archive = zip::ZipArchive::new(Cursor::new(bytes))
        .map_err(|_| error("UnsupportedFile", "intake: the file is not a zip archive"))?;
    if archive.len() > limits.max_zip_entries {
        return Err(error(
            "LimitExceeded",
            format!(
                "intake: the zip has {} entries; the limit is {}",
                archive.len(),
                limits.max_zip_entries
            ),
        ));
    }
    let mut total = 0u64;
    for i in 0..archive.len() {
        let f = archive.by_index_data(i).map_err(malformed)?;
        let name = f.name().map_err(malformed)?;
        let short = name.chars().take(80).collect::<String>();
        if name.is_empty() {
            return Err(error(
                "UnsafeArchive",
                "intake: the zip has an entry with no name",
            ));
        }
        let b = name.as_bytes();
        if name.starts_with(['/', '\\'])
            || b.len() >= 3
                && b[0].is_ascii_alphabetic()
                && b[1] == b':'
                && [b'/', b'\\'].contains(&b[2])
        {
            return Err(error(
                "UnsafeArchive",
                format!("intake: the zip entry {short:?} has an absolute path"),
            ));
        }
        if name.replace('\\', "/").split('/').any(|s| s == "..") {
            return Err(error(
                "UnsafeArchive",
                format!("intake: the zip entry {short:?} climbs out of the archive"),
            ));
        }
        if f.unix_mode().is_some_and(|m| m & 0o170000 == 0o120000) {
            return Err(error(
                "UnsafeArchive",
                format!("intake: the zip entry {short:?} is a symlink"),
            ));
        }
        if f.encrypted() {
            return Err(error(
                "UnsafeArchive",
                format!("intake: the zip entry {short:?} is encrypted"),
            ));
        }
        if f.is_dir() {
            continue;
        }
        if f.size() > limits.max_bytes {
            return Err(error(
                "LimitExceeded",
                format!(
                    "intake: the zip entry {short:?} is larger than {}",
                    crate::size_text(limits.max_bytes, false)
                ),
            ));
        }
        if f.size() >= 1024
            && (f.compressed_size() == 0
                || f.size() as f64 / f.compressed_size() as f64 > limits.max_ratio)
        {
            return Err(error(
                "LimitExceeded",
                format!(
                    "intake: the zip entry {short:?} compresses more than {} to 1",
                    limits.max_ratio
                ),
            ));
        }
        total = total
            .checked_add(f.size())
            .ok_or_else(|| error("LimitExceeded", "intake: the zip size overflows"))?;
    }
    if total > limits.max_zip_bytes {
        return Err(error(
            "LimitExceeded",
            format!(
                "intake: the zip expands to {total} bytes; the limit is {}",
                limits.max_zip_bytes
            ),
        ));
    }
    Ok(archive)
}
pub fn validate(bytes: &[u8], name: &str, limits: &Limits) -> Result<&'static str> {
    let (mime, ext) = mime(name)?;
    check_size(bytes.len() as u64, limits.max_bytes)?;
    if ext == "pdf" {
        if !bytes.starts_with(b"%PDF-") {
            return Err(error("UnsupportedFile", "intake: the file is not a PDF"));
        }
        let pages = pdf_pages(bytes);
        if pages > limits.max_pdf_pages {
            return Err(error(
                "LimitExceeded",
                format!(
                    "intake: the PDF has {pages} pages; the limit is {}",
                    limits.max_pdf_pages
                ),
            ));
        }
    }
    if ext == "zip" {
        zip_info(bytes, limits)?;
    }
    if matches!(ext.as_str(), "png" | "jpg" | "jpeg" | "heic") && !image_magic(&ext, bytes) {
        return Err(error("UnsupportedFile", "intake: the file is not the image its name says"));
    }
    Ok(mime)
}
/// True when `bytes` start like a PNG, JPEG or HEIC file, matching the extension, so only real
/// images reach the OCR program.
pub fn image_magic(ext: &str, bytes: &[u8]) -> bool {
    match ext {
        "png" => bytes.starts_with(b"\x89PNG\r\n\x1a\n"),
        "jpg" | "jpeg" => bytes.starts_with(&[0xff, 0xd8, 0xff]),
        "heic" => {
            bytes.get(4..8) == Some(b"ftyp")
                && bytes.get(8..12).is_some_and(|brand| {
                    [b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1"]
                        .iter()
                        .any(|b| brand == *b)
                })
        }
        _ => false,
    }
}
fn store(root: &Path, sha: &str, bytes: &[u8]) -> Result<()> {
    let target = root.join(sha);
    if target.exists() {
        return fs::set_permissions(target, fs::Permissions::from_mode(0o600)).map_err(io);
    }
    let tmp = root.join(format!(".tmp-{}", crate::random_token("").map_err(io)?));
    let result = (|| {
        let mut file = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&tmp)
            .map_err(io)?;
        file.write_all(bytes).map_err(io)?;
        fs::rename(&tmp, &target).map_err(io)
    })();
    let _ = fs::remove_file(tmp);
    result
}
pub fn extract(bytes: &[u8], dest: &Path, limits: &Limits) -> Result<Vec<(String, String)>> {
    check_size(bytes.len() as u64, limits.max_bytes)?;
    let mut archive = zip_info(bytes, limits)?;
    secure_dir(dest)?;
    let mut out = vec![];
    for i in 0..archive.len() {
        let mut entry = archive.by_index(i).map_err(malformed)?;
        if entry.is_dir() {
            continue;
        }
        let name = entry.name().map_err(malformed)?.into_owned();
        let mut bytes = vec![];
        entry
            .by_ref()
            .take(limits.max_bytes.saturating_add(1))
            .read_to_end(&mut bytes)
            .map_err(malformed)?;
        check_size(bytes.len() as u64, limits.max_bytes)?;
        let sha = crate::hash(&bytes);
        store(dest, &sha, &bytes)?;
        out.push((sha, name));
    }
    Ok(out)
}
pub struct Catalog<'a> {
    pub conn: &'a Connection,
    pub limits: Limits,
    pub root: PathBuf,
    pub files: PathBuf,
    pub extracted: PathBuf,
}
impl<'a> Catalog<'a> {
    pub fn new(data: &Path, conn: &'a Connection, limits: Limits) -> Result<Self> {
        let root = data.join("intake");
        let files = root.join("files");
        let extracted = root.join("extracted");
        for path in [&root, &files, &extracted] {
            secure_dir(path)?;
        }
        Ok(Self {
            conn,
            limits,
            root,
            files,
            extracted,
        })
    }
    pub fn add(&self, bytes: &[u8], name: &str, parent: Option<&str>) -> Result<String> {
        let name = Path::new(name)
            .file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .trim()
            .chars()
            .take(255)
            .collect::<String>();
        let mime = validate(bytes, &name, &self.limits)?;
        let sha = crate::hash(bytes);
        store(&self.files, &sha, bytes)?;
        self.conn.execute("INSERT OR IGNORE INTO intake_files(sha,original_name,size,mime,added_at,status,parent_sha) VALUES(?,?,?,?,?,'new',?)",params![sha,name,bytes.len() as i64,mime,crate::now(),parent]).map_err(io)?;
        Ok(sha)
    }
    pub fn get(&self, sha: &str) -> Result<PathBuf> {
        if sha.len() != 64
            || !sha
                .bytes()
                .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c))
        {
            return Err(error("IntakeError", "intake: bad sha"));
        }
        Ok(self.files.join(sha))
    }
    pub fn entry(&self, sha: &str) -> Result<Value> {
        let rows = views::db::rows(self.conn, "SELECT * FROM intake_files WHERE sha=?", [sha])
            .map_err(io)?;
        Ok(rows.into_iter().next().map_or(Value::Null, |r| json!(r)))
    }
    pub fn record(
        &self,
        sha: &str,
        parser: Option<&str>,
        version: Option<&str>,
        status: Option<&str>,
        error: Option<&str>,
        rows: Option<i64>,
    ) -> Result<()> {
        self.conn.execute("UPDATE intake_files SET parser=COALESCE(?,parser),parser_version=COALESCE(?,parser_version),status=COALESCE(?,status),rows=COALESCE(?,rows),error=? WHERE sha=?",params![parser,version,status,rows,error,sha]).map_err(io)?;
        Ok(())
    }
    pub fn extract(&self, sha: &str) -> Result<Vec<(String, String)>> {
        extract(
            &read(&self.get(sha)?, self.limits.max_bytes)?,
            &self.extracted.join(sha),
            &self.limits,
        )
    }
}
