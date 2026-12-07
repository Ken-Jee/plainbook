use crate::Result;
use serde_json::{Value, json};
use std::{
    io::{Read, Write},
    net::{IpAddr, TcpListener, TcpStream},
    time::{Duration, Instant},
};
use views::py::Get;
pub fn check_bind(raw: &str) -> Result<IpAddr> {
    let ip = raw
        .parse::<IpAddr>()
        .map_err(|_| format!("not an IP address: {raw:?}"))?;
    let private = match ip {
        IpAddr::V4(v) => v.is_private() || v.is_loopback() || v.is_link_local(),
        IpAddr::V6(v) => v.is_loopback() || v.is_unique_local() || v.is_unicast_link_local(),
    };
    if ip.is_unspecified() || !private {
        return Err(format!(
            "refusing to serve on {ip}: only a private-network or loopback address"
        ));
    }
    Ok(ip)
}
pub fn page_html(token: &str, done: &str, nonce: &str) -> String {
    let encoded = |v: &str| {
        String::from_utf8(views::json::dumps(&json!(v)))
            .unwrap()
            .replace('<', "\\u003c")
    };
    include_str!("link-page.html")
        .replace("\"__LINKTOKEN__\"", &encoded(token))
        .replace("\"__DONE__\"", &encoded(done))
        .replace("\"__NONCE__\"", &encoded(nonce))
}
fn reply(stream: &mut TcpStream, status: u16, body: &[u8], ctype: &str) -> Result<()> {
    let reason = match status {
        200 => "OK",
        400 => "Bad Request",
        403 => "Forbidden",
        404 => "Not Found",
        410 => "Gone",
        _ => "Not Implemented",
    };
    write!(stream,"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nCache-Control: no-store\r\nReferrer-Policy: no-referrer\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",body.len()).and_then(|_|stream.write_all(body)).map_err(|e|e.to_string())
}
pub fn serve_once(
    token: &str,
    bind: &str,
    port: u16,
    expiry: Duration,
    mut ready: impl FnMut(&str),
) -> Result<Value> {
    let ip = check_bind(bind)?;
    let listener = TcpListener::bind((ip, port)).map_err(|e| e.to_string())?;
    listener.set_nonblocking(true).map_err(|e| e.to_string())?;
    let path = format!("/{}", crate::random_token("")?);
    let done = format!("{path}/done");
    let nonce = crate::random_token("")?;
    let page = page_html(token, &done, &nonce);
    let addr = listener.local_addr().map_err(|e| e.to_string())?;
    ready(&format!("http://{addr}{path}"));
    let end = Instant::now() + expiry;
    while Instant::now() < end {
        let (mut stream, _) = match listener.accept() {
            Ok(s) => s,
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(20));
                continue;
            }
            Err(e) => return Err(e.to_string()),
        };
        let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));
        let mut header = vec![];
        let mut byte = [0];
        while header.len() < 64 * 1024 {
            match stream.read(&mut byte) {
                Ok(1) => header.push(byte[0]),
                _ => break,
            };
            if header.ends_with(b"\r\n\r\n") {
                break;
            }
        }
        if !header.ends_with(b"\r\n\r\n") {
            let _ = reply(
                &mut stream,
                400,
                b"bad request",
                "text/plain; charset=utf-8",
            );
            continue;
        }
        let header = String::from_utf8_lossy(&header);
        let mut lines = header.split("\r\n");
        let request = lines
            .next()
            .unwrap_or("")
            .split_whitespace()
            .collect::<Vec<_>>();
        let method = request.first().copied().unwrap_or("");
        let target = request.get(1).copied().unwrap_or("");
        if method == "GET" {
            if target != path {
                let _ = reply(&mut stream, 404, b"not found", "text/plain; charset=utf-8");
            } else {
                let _ = reply(
                    &mut stream,
                    200,
                    page.as_bytes(),
                    "text/html; charset=utf-8",
                );
            }
            continue;
        }
        if method != "POST" {
            let _ = reply(
                &mut stream,
                501,
                b"not implemented",
                "text/plain; charset=utf-8",
            );
            continue;
        }
        if target != done {
            let _ = reply(&mut stream, 404, b"not found", "text/plain; charset=utf-8");
            continue;
        }
        let length = lines
            .filter_map(|l| l.split_once(':'))
            .find(|(k, _)| k.eq_ignore_ascii_case("content-length"))
            .map(|(_, v)| v.trim().parse::<usize>())
            .transpose()
            .ok()
            .flatten()
            .unwrap_or(0)
            .min(4096);
        let mut body = vec![0; length];
        if stream.read_exact(&mut body).is_err() {
            let _ = reply(
                &mut stream,
                400,
                b"bad request",
                "text/plain; charset=utf-8",
            );
            continue;
        }
        let value = if body.is_empty() {
            Ok(json!({}))
        } else {
            serde_json::from_slice::<Value>(&body)
        };
        let Ok(value) = value else {
            let _ = reply(
                &mut stream,
                400,
                b"bad request",
                "text/plain; charset=utf-8",
            );
            continue;
        };
        let sent = value.at("nonce").as_str().unwrap_or("");
        let same = sent.len() == nonce.len()
            && sent
                .bytes()
                .zip(nonce.bytes())
                .fold(0u8, |n, (a, b)| n | (a ^ b))
                == 0;
        if !value.is_object() || !same {
            let _ = reply(&mut stream, 403, b"forbidden", "text/plain; charset=utf-8");
            continue;
        }
        let public = value.at("public_token").as_str().unwrap_or("");
        if !regex::Regex::new(r"\Apublic-(sandbox|production)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\z").unwrap().is_match(public){let _=reply(&mut stream,400,b"bad token","text/plain; charset=utf-8");continue;}
        let institution = value
            .at("institution")
            .as_str()
            .filter(|s| s.chars().count() < 64);
        reply(&mut stream, 200, b"ok", "text/plain; charset=utf-8")?;
        return Ok(json!({"public_token":public,"institution":institution}));
    }
    Err("the link page expired after 10 minutes without a bank being linked".into())
}
