use crate::http::{App, Out};
use crate::receipts::rfail;
use axum::body::Body;
use axum::http::request::Parts;
use http_body_util::BodyExt;
use receipts::routes::{self as rr, INBOX, MARKER};
use sha2::{Digest, Sha256};
use std::io::Write;
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

const MAX_BYTES: usize = 15 * 1024 * 1024;
const HEIC_BRANDS: [&[u8]; 8] = [
    b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1",
];

fn ext(mime: &str) -> Option<&'static str> {
    match mime {
        "image/jpeg" => Some("jpg"),
        "image/png" => Some("png"),
        "image/heic" => Some("heic"),
        "application/pdf" => Some("pdf"),
        _ => None,
    }
}

fn magic_ok(mime: &str, head: &[u8]) -> bool {
    match mime {
        "image/jpeg" => head.starts_with(b"\xff\xd8\xff"),
        "image/png" => head.starts_with(b"\x89PNG\r\n\x1a\n"),
        "application/pdf" => head.starts_with(b"%PDF-"),
        "image/heic" => {
            head.get(4..8) == Some(b"ftyp")
                && head.get(8..12).is_some_and(|b| HEIC_BRANDS.contains(&b))
        }
        _ => false,
    }
}

fn session_ok(s: &str) -> bool {
    (1..=64).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

fn free_bytes(dir: &Path) -> u64 {
    let Ok(c) = std::ffi::CString::new(dir.as_os_str().as_encoded_bytes()) else {
        return 0;
    };
    let mut st = std::mem::MaybeUninit::<libc::statvfs>::zeroed();
    if unsafe { libc::statvfs(c.as_ptr(), st.as_mut_ptr()) } != 0 {
        return 0;
    }
    let st = unsafe { st.assume_init() };
    st.f_bavail as u64 * st.f_frsize as u64
}

enum Got {
    Ok(String, String),
    Fail(u16, &'static str),
}

enum Authority {
    Session { cookie: Option<String>, csrf: Option<String> },
    Receipt(String),
}

impl Authority {
    fn check(&self, app: &App, hub: &crate::hub::Hub) -> Result<Option<i64>, Out> {
        let (actor, channel, token_id) = match self {
            Self::Session { cookie, csrf } => {
                let actor = app.sessions.resolve(cookie.as_deref())
                    .map_err(|_| Out::error(401, "sign in"))?;
                if !app.sessions.valid_request_token(cookie.as_deref(), csrf.as_deref()) {
                    return Err(Out::error(403, crate::auth::REQUEST_TOKEN_ERROR));
                }
                (actor, crate::permission::Channel::Browser, None)
            }
            Self::Receipt(raw) => {
                let row = rr::receipt_token(&hub.hub, raw).map_err(rfail)?
                    .filter(|row| row.get("revoked_at").is_none_or(|v| v.is_null() || v.as_str() == Some("")))
                    .ok_or_else(|| Out::error(401, "upload token not valid"))?;
                let id = row.get("id").and_then(serde_json::Value::as_i64)
                    .ok_or_else(|| Out::crash("OperationalError"))?;
                let actor = hub.identity.grant(&hub.hub, "receipt", id, &platform::hash(raw))
                    .map_err(|_| Out::error(401, "upload token not valid"))?;
                (actor, crate::permission::Channel::Receipt, Some(id))
            }
        };
        crate::permission::Access { actor, channel }
            .check(hub, Some(crate::permission::Operation::ReceiptUpload))?;
        Ok(token_id)
    }
}

async fn receive(body: Body, length: usize, mime: &str, inbox: &Path) -> std::io::Result<Got> {
    hub_store::hubdb::private_dir(inbox)?;
    let name = format!("{}.part", crate::auth::random_hex(16));
    let tmp = inbox.join(&name);
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)?;
    match stream(body, length, 12, |head| magic_ok(mime, head), &mut f).await {
        Ok(Ok(sha)) => {
            if mime == "image/jpeg" {
                if let Err(e) = tokio::task::block_in_place(|| strip_file(&tmp)) {
                    let _ = std::fs::remove_file(&tmp);
                    return Err(e);
                }
            }
            Ok(Got::Ok(name, sha))
        }
        Ok(Err((s, m))) => {
            let _ = std::fs::remove_file(&tmp);
            Ok(Got::Fail(s, m))
        }
        Err(e) => {
            let _ = std::fs::remove_file(&tmp);
            Err(e)
        }
    }
}

/// Copies exactly `length` bytes of an upload into `f`, refusing it when its first `head_len` bytes
/// fail `ok`. Returns the SHA-256 of what was written, or the status and message to answer with.
pub(crate) async fn stream(
    mut body: Body,
    length: usize,
    head_len: usize,
    ok: impl Fn(&[u8]) -> bool,
    f: &mut std::fs::File,
) -> std::io::Result<Result<String, (u16, &'static str)>> {
    let mut h = Sha256::new();
    let (mut got, mut head) = (0usize, Vec::with_capacity(head_len));
    while got < length {
        let frame = match tokio::time::timeout(Duration::from_secs(120), body.frame()).await {
            Err(_) => return Ok(Err((408, "upload timed out"))),
            Ok(None) | Ok(Some(Err(_))) => return Ok(Err((400, "upload cut short"))),
            Ok(Some(Ok(fr))) => fr,
        };
        let Ok(chunk) = frame.into_data() else {
            continue;
        };
        let chunk = &chunk[..chunk.len().min(length - got)];
        if head.len() < head_len {
            head.extend_from_slice(&chunk[..chunk.len().min(head_len - head.len())]);
            if (head.len() >= head_len || got + chunk.len() >= length) && !ok(&head) {
                return Ok(Err((415, "the file is not the type it says")));
            }
        }
        got += chunk.len();
        tokio::task::block_in_place(|| {
            h.update(chunk);
            f.write_all(chunk)
        })?;
    }
    Ok(Ok(crate::auth::hex(&h.finalize())))
}

/// Rewrites an uploaded JPEG without its metadata (EXIF with GPS location, XMP, IPTC), keeping
/// only the orientation so the photo still shows the right way up. Left as is when there is
/// nothing to remove or the file does not parse.
fn strip_file(path: &Path) -> std::io::Result<()> {
    let bytes = std::fs::read(path)?;
    let Some(clean) = strip_jpeg_metadata(&bytes) else {
        return Ok(());
    };
    let tmp = path.with_extension("strip");
    let result = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&tmp)
        .and_then(|mut f| f.write_all(&clean))
        .and_then(|_| std::fs::rename(&tmp, path));
    if result.is_err() {
        let _ = std::fs::remove_file(&tmp);
    }
    result
}

fn exif_orientation(tiff: &[u8]) -> Option<u16> {
    let big = match tiff.get(..2)? {
        b"MM" => true,
        b"II" => false,
        _ => return None,
    };
    let u16_at = |at: usize| {
        tiff.get(at..at + 2)
            .map(|b| if big { u16::from_be_bytes([b[0], b[1]]) } else { u16::from_le_bytes([b[0], b[1]]) })
    };
    let u32_at = |at: usize| {
        tiff.get(at..at + 4).map(|b| {
            let b = [b[0], b[1], b[2], b[3]];
            if big { u32::from_be_bytes(b) } else { u32::from_le_bytes(b) }
        })
    };
    let ifd = u32_at(4)? as usize;
    let count = u16_at(ifd)? as usize;
    (0..count.min(512))
        .map(|k| ifd + 2 + 12 * k)
        .find(|&at| u16_at(at) == Some(0x0112) && u16_at(at + 2) == Some(3))
        .and_then(|at| u16_at(at + 8))
        .filter(|o| (1..=8).contains(o))
}

/// The JPEG without APP1 (EXIF, XMP) and APP13 (IPTC) segments; a minimal EXIF segment holding
/// only the orientation takes the first EXIF segment's place. `None` when nothing needs removing
/// or the segments do not parse.
fn strip_jpeg_metadata(bytes: &[u8]) -> Option<Vec<u8>> {
    if !bytes.starts_with(&[0xff, 0xd8]) {
        return None;
    }
    let mut out = bytes[..2].to_vec();
    let (mut at, mut removed, mut placed) = (2, false, false);
    loop {
        if bytes.get(at) != Some(&0xff) {
            return None;
        }
        let marker = *bytes.get(at + 1)?;
        if marker == 0xff {
            at += 1;
            continue;
        }
        if marker == 0xda || marker == 0xd9 {
            out.extend_from_slice(&bytes[at..]);
            break;
        }
        if marker == 0x01 || (0xd0..=0xd7).contains(&marker) {
            out.extend_from_slice(&bytes[at..at + 2]);
            at += 2;
            continue;
        }
        let length = u16::from_be_bytes([*bytes.get(at + 2)?, *bytes.get(at + 3)?]) as usize;
        let end = at + 2 + length;
        if length < 2 || end > bytes.len() {
            return None;
        }
        if marker == 0xe1 || marker == 0xed {
            removed = true;
            let payload = &bytes[at + 4..end];
            if !placed && marker == 0xe1 && payload.starts_with(b"Exif\0\0") {
                placed = true;
                if let Some(orientation) = exif_orientation(&payload[6..]) {
                    out.extend_from_slice(&[0xff, 0xe1, 0, 34]);
                    out.extend_from_slice(b"Exif\0\0MM\0\x2a\0\0\0\x08\0\x01\x01\x12\0\x03\0\0\0\x01");
                    out.extend_from_slice(&orientation.to_be_bytes());
                    out.extend_from_slice(&[0, 0, 0, 0, 0, 0]);
                }
            }
        } else {
            out.extend_from_slice(&bytes[at..end]);
        }
        at = end;
    }
    removed.then_some(out)
}

fn marker(data_dir: &Path, stamp: &str) -> std::io::Result<()> {
    let mut f = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(true)
        .mode(0o600)
        .open(data_dir.join(MARKER))?;
    writeln!(f, "{stamp}")
}

pub(crate) async fn locked<T: Send + 'static>(
    app: &Arc<App>,
    f: impl FnOnce(&App) -> T + Send + 'static,
) -> Option<T> {
    let app = app.clone();
    tokio::task::spawn_blocking(move || f(&app)).await.ok()
}

pub async fn route(app: &Arc<App>, parts: &Parts, query: &[(String, String)], body: Body) -> Out {
    let cfg = &app.cfg;
    if !cfg.receipts {
        return Out::error(404, "not found");
    }
    if parts.method != axum::http::Method::POST {
        return Out::error(405, "method not allowed");
    }
    let hdr = |k: &str| parts.headers.get(k).and_then(|v| v.to_str().ok());
    let authority = if let Some(auth) = parts.headers.get("authorization") {
        let auth = String::from_utf8_lossy(auth.as_bytes()).into_owned();
        let (scheme, raw) = auth.split_once(' ').unwrap_or((auth.as_str(), ""));
        let raw = raw.trim();
        if !scheme.eq_ignore_ascii_case("bearer") || raw.is_empty() {
            return Out::error(401, "upload token not valid");
        }
        Authority::Receipt(raw.to_owned())
    } else {
        let cookie = crate::auth::token(hdr("cookie"));
        let csrf = hdr(crate::auth::REQUEST_TOKEN_HEADER).map(str::to_owned);
        if !crate::auth::origin_ok(&parts.headers, &app.cfg, false) {
            return Out::error(403, "cross-site request refused");
        }
        Authority::Session { cookie, csrf }
    };
    let (authority, token_id) = match locked(app, move |app| {
        let hub = app.hub();
        authority.check(app, &hub).map(|id| (authority, id))
    }).await {
        Some(Ok(value)) => value,
        Some(Err(out)) => return out,
        None => return Out::crash("PanicException"),
    };
    let mime = hdr("content-type")
        .unwrap_or("")
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let Some(ext) = ext(&mime) else {
        return Out::error(415, "send a JPEG, PNG, HEIC or PDF");
    };
    if parts.headers.contains_key("transfer-encoding") {
        return Out::error(411, "length required");
    }
    let Some(length) = hdr("content-length").and_then(views::unicode::int) else {
        return Out::error(411, "length required");
    };
    if length <= 0 {
        return Out::error(400, "empty upload");
    }
    if length as u64 > MAX_BYTES as u64 {
        return Out::error(413, "a receipt photo can be at most 15 MB");
    }
    let session = query
        .iter()
        .rev()
        .find(|(k, _)| k == "session")
        .map(|(_, v)| v.clone());
    if session.as_deref().is_some_and(|s| !session_ok(s)) {
        return Out::error(400, "bad session");
    }
    if free_bytes(&cfg.data_dir) < cfg.receipts_min_free_mb * 1024 * 1024 {
        return Out::error(507, "server storage nearly full");
    }
    let today = match crate::hub::today_fail() {
        Ok(t) => t.iso(),
        Err(f) => return crate::http::fail(f),
    };
    let day = today.clone();
    match locked(app, move |a| {
        rr::receipt_upload_allowed(&a.hub().hub, token_id, &day)
    })
    .await
    {
        Some(Ok(())) => {}
        Some(Err(e)) => return rfail(e),
        None => return Out::crash("PanicException"),
    }
    let _upload = match locked(app, |a| hub_store::heavylock::shared_file(&a.cfg.data_dir.join("uploads.lock"), true)).await {
        Some(Ok(held)) => held,
        _ => return Out::crash("OperationalError"),
    };
    let inbox = cfg.data_dir.join(INBOX);
    let (tmp, sha) = match receive(body, length as usize, &mime, &inbox).await {
        Ok(Got::Ok(t, s)) => (t, s),
        Ok(Got::Fail(s, m)) => return Out::error(s, m),
        Err(_) => return Out::crash("OSError"),
    };
    locked(app, move |a| {
        let hub = a.hub();
        let publication = a.sessions.identity.publication_fence();
        let _publication = match publication {
            Ok(held) => held,
            Err(_) => {
                let _ = std::fs::remove_file(inbox.join(&tmp));
                return Out::crash("OperationalError");
            }
        };
        let token_id = match authority.check(a, &hub) {
            Ok(id) => id,
            Err(out) => {
                let _ = std::fs::remove_file(inbox.join(&tmp));
                return out;
            }
        };
        insert(
            a,
            &hub,
            &inbox,
            &tmp,
            &sha,
            &mime,
            ext,
            length,
            token_id,
            session.as_deref(),
            &today,
        )
    })
    .await
    .unwrap_or_else(|| Out::crash("PanicException"))
}

#[allow(clippy::too_many_arguments)]
fn insert(
    app: &App,
    hub: &crate::hub::Hub,
    inbox: &Path,
    tmp: &str,
    sha: &str,
    mime: &str,
    ext: &str,
    size: i64,
    token_id: Option<i64>,
    session: Option<&str>,
    today: &str,
) -> Out {
    let mut fin: Option<PathBuf> = None;
    let up = rr::Upload {
        mime,
        size,
        raw_sha: sha,
        token_id,
        session,
    };
    let res = rr::receipt_upload(&hub.hub, &up, today, &mut || {
        let name = format!("{}.{ext}", tmp.trim_end_matches(".part"));
        std::fs::rename(inbox.join(tmp), inbox.join(&name))
            .map_err(|_| receipts::pyv::Fail::Py("OSError"))?;
        fin = Some(inbox.join(&name));
        Ok(name)
    });
    hub.bump();
    match res {
        Ok((v, stamp)) => {
            if marker(&app.cfg.data_dir, &stamp).is_err() {
                return Out::crash("OSError");
            }
            Out::json(201, &v)
        }
        Err(e) => {
            if let Some(p) = fin {
                let _ = std::fs::remove_file(p);
            }
            let _ = std::fs::remove_file(inbox.join(tmp));
            rfail(e)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::strip_jpeg_metadata;

    fn segment(marker: u8, payload: &[u8]) -> Vec<u8> {
        let mut out = vec![0xff, marker];
        out.extend_from_slice(&((payload.len() + 2) as u16).to_be_bytes());
        out.extend_from_slice(payload);
        out
    }

    #[test]
    fn location_metadata_is_removed_and_orientation_kept() {
        // EXIF, little-endian, IFD0 with Orientation=6 and a GPS pointer.
        let mut tiff = b"II\x2a\0\x08\0\0\0\x02\0".to_vec();
        tiff.extend_from_slice(&[0x12, 0x01, 3, 0, 1, 0, 0, 0, 6, 0, 0, 0]);
        tiff.extend_from_slice(&[0x25, 0x88, 4, 0, 1, 0, 0, 0, 0x26, 0, 0, 0]);
        tiff.extend_from_slice(&[0, 0, 0, 0]);
        tiff.extend_from_slice(b"GPS 40.7128N 74.0060W");
        let mut exif = b"Exif\0\0".to_vec();
        exif.extend_from_slice(&tiff);
        let mut jpeg = vec![0xff, 0xd8];
        jpeg.extend(segment(0xe0, b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0"));
        jpeg.extend(segment(0xe1, &exif));
        jpeg.extend(segment(0xe1, b"http://ns.adobe.com/xap/1.0/\0<x:xmpmeta>GPS</x:xmpmeta>"));
        jpeg.extend(segment(0xed, b"Photoshop 3.0\0location"));
        jpeg.extend(segment(0xdb, &[0; 65]));
        jpeg.extend_from_slice(&[0xff, 0xda, 0, 2, 1, 2, 3, 0xff, 0xd9]);
        let clean = strip_jpeg_metadata(&jpeg).expect("metadata removed");
        let text = String::from_utf8_lossy(&clean);
        assert!(!text.contains("GPS") && !text.contains("location") && !text.contains("xmpmeta"));
        assert!(clean.starts_with(&[0xff, 0xd8, 0xff, 0xe0]));
        assert!(clean.ends_with(&[0xff, 0xda, 0, 2, 1, 2, 3, 0xff, 0xd9]));
        let at = clean.windows(6).position(|w| w == b"Exif\0\0").expect("orientation kept");
        assert_eq!(super::exif_orientation(&clean[at + 6..]), Some(6));
    }

    #[test]
    fn a_photo_without_metadata_is_left_alone() {
        let mut jpeg = vec![0xff, 0xd8];
        jpeg.extend(segment(0xe0, b"JFIF\0"));
        jpeg.extend_from_slice(&[0xff, 0xda, 0, 2, 9, 0xff, 0xd9]);
        assert_eq!(strip_jpeg_metadata(&jpeg), None);
        assert_eq!(strip_jpeg_metadata(b"not a jpeg"), None);
        assert_eq!(strip_jpeg_metadata(&[0xff, 0xd8, 0xff, 0xe1, 0xff, 0xff]), None);
    }
}
