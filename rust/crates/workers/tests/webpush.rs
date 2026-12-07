use std::cell::Cell;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, SocketAddr, TcpListener, TcpStream};
use std::sync::mpsc;

use p256::ecdsa::signature::Verifier;
use p256::ecdsa::{Signature, VerifyingKey};
use workers::webpush::{self, SendError, Transport};

const AS_PRIVATE: &str = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw";
const AS_PUBLIC: &str = "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8";
const UA_PRIVATE: &str = "q1dXpw3UpT5VOmu_cf_v6ih07Aems3njxI-JWgLcM94";
const UA_PUBLIC: &str = "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4";
const SALT: &str = "DGv6ra1nlYgDCS1FRnbzlw";
const AUTH: &str = "BTBZMqHH6r4Tts7J_aSIgg";
const PLAINTEXT: &str = "When I grow up, I want to be a watermelon";
const BODY: &str = "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6\
cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN";

fn vapid_parts(h: &str) -> (String, String, String, String) {
    let rest = h.strip_prefix("vapid t=").expect("vapid t=");
    let (jwt, k) = rest.split_once(", k=").expect(", k=");
    let p: Vec<&str> = jwt.split('.').collect();
    assert_eq!(p.len(), 3, "{h}");
    (p[0].into(), p[1].into(), p[2].into(), k.into())
}

fn auth_secret() -> String {
    let mut a = [0u8; 16];
    getrandom::fill(&mut a).unwrap();
    webpush::b64u(&a)
}

#[test]
fn rfc_8291_test_vector() {
    assert_eq!(webpush::public_from_private(AS_PRIVATE).unwrap(), AS_PUBLIC);
    assert_eq!(webpush::public_from_private(UA_PRIVATE).unwrap(), UA_PUBLIC);
    let salt: [u8; 16] = webpush::b64u_dec(SALT).unwrap().try_into().unwrap();
    let body = webpush::encrypt(PLAINTEXT.as_bytes(), UA_PUBLIC, AUTH, Some(AS_PRIVATE), Some(salt), 0).unwrap();
    assert_eq!(webpush::b64u(&body), BODY);
    assert_eq!(webpush::decrypt(&webpush::b64u_dec(BODY).unwrap(), UA_PRIVATE, AUTH).unwrap(), PLAINTEXT.as_bytes());

    let a = webpush::encrypt(b"x", UA_PUBLIC, AUTH, None, None, 256).unwrap();
    let b = webpush::encrypt(b"x", UA_PUBLIC, AUTH, None, None, 256).unwrap();
    assert_ne!(a[..16], b[..16]);
    assert_ne!(a[21..86], b[21..86]);
    assert_eq!(a.len(), 86 + 257 + 16);
    assert_eq!(webpush::decrypt(&a, UA_PRIVATE, AUTH).unwrap(), b"x");
    assert_eq!(webpush::encrypt(&[b'x'; 4080], UA_PUBLIC, AUTH, None, None, 0).unwrap_err().0, "payload too large for one record");
    assert!(webpush::encrypt(b"x", &webpush::b64u(&[4u8; 65]), AUTH, None, None, 0).is_err());

    for (bad, why) in [
        ("", "the VAPID key is not base64url"),
        ("not base64 !", "the VAPID key is not base64url"),
        (&webpush::b64u(&[0u8; 31]), "the VAPID key is not a 32-byte P-256 scalar"),
        (&webpush::b64u(&[0xffu8; 32]), "the VAPID key is not a valid P-256 scalar"),
        (&webpush::b64u(&[0u8; 32]), "the VAPID key is not a valid P-256 scalar"),
    ] {
        assert_eq!(webpush::public_from_private(bad).unwrap_err().0, why);
    }
}

#[test]
fn rfc_8292_vapid_header_verifies_with_exact_claims() {
    let (private, public) = webpush::generate_key();
    assert!(webpush::valid_public_key(&public));
    let h = webpush::vapid_header("https://Web.Push.Apple.com/x/y?z=1", &private, "mailto:a\u{e9}\"b@example.invalid", 1_900_000_000)
        .unwrap();
    let (head, claims, sig, k) = vapid_parts(&h);
    assert_eq!(k, public);
    let header: serde_json::Value = serde_json::from_slice(&webpush::b64u_dec(&head).unwrap()).unwrap();
    let decoded_claims: serde_json::Value = serde_json::from_slice(&webpush::b64u_dec(&claims).unwrap()).unwrap();
    assert_eq!(header, serde_json::json!({"typ":"JWT","alg":"ES256"}));
    assert_eq!(decoded_claims, serde_json::json!({"aud":"https://web.push.apple.com","exp":1900043200i64,"sub":"mailto:aé\"b@example.invalid"}));
    let key = VerifyingKey::from_sec1_bytes(&webpush::b64u_dec(&k).unwrap()).unwrap();
    let sig = Signature::from_slice(&webpush::b64u_dec(&sig).unwrap()).unwrap();
    key.verify(format!("{head}.{claims}").as_bytes(), &sig).unwrap();
    assert!(key.verify(format!("{head}.{claims}x").as_bytes(), &sig).is_err());
}

#[test]
fn base64url_accepts_keys_and_rejects_malformed_input() {
    for (encoded, plain) in [("QQ", b"A".as_slice()), ("QQ==", b"A".as_slice()), ("QUI=", b"AB".as_slice()), ("QUJD", b"ABC".as_slice())] {
        assert_eq!(webpush::b64u_dec(encoded).unwrap(), plain);
    }
    for malformed in ["", "Q", "QU==QUJD", "QQ==QU", "QUI=a", "QQ=a=", "QU JD", "!QUJD", "é"] {
        assert!(webpush::b64u_dec(malformed).is_err(), "{malformed:?}");
    }
    for size in [1, 16, 32, 65, 257, 1024] {
        let bytes = vec![0xa5; size];
        assert_eq!(webpush::b64u_dec(&webpush::b64u(&bytes)).unwrap(), bytes);
    }
}

struct Received {
    path: String,
    headers: Vec<(String, String)>,
    body_len: usize,
    payload: Result<Vec<u8>, String>,
}

fn fake_push_service(ua_priv: String, auth: String) -> (SocketAddr, mpsc::Receiver<Received>) {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let addr = listener.local_addr().unwrap();
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        for conn in listener.incoming() {
            let mut conn = conn.unwrap();
            let mut reader = BufReader::new(conn.try_clone().unwrap());
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let path = line.split(' ').nth(1).unwrap_or("").to_string();
            let mut headers = Vec::new();
            loop {
                let mut h = String::new();
                reader.read_line(&mut h).unwrap();
                let h = h.trim_end();
                if h.is_empty() {
                    break;
                }
                let (k, v) = h.split_once(": ").unwrap();
                headers.push((k.to_string(), v.to_string()));
            }
            let len: usize = headers.iter().find(|(k, _)| k == "Content-Length").map_or(0, |(_, v)| v.parse().unwrap());
            let mut body = vec![0u8; len];
            reader.read_exact(&mut body).unwrap();
            let status: u16 = path.trim_start_matches("/s/").split('?').next().unwrap().parse().unwrap_or(400);
            let payload = webpush::decrypt(&body, &ua_priv, &auth).map_err(|e| e.0);
            headers.retain(|(k, _)| k != "Host" && k != "Connection");
            tx.send(Received { path, headers, body_len: len, payload }).unwrap();
            write!(conn, "HTTP/1.1 {status} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").unwrap();
        }
    });
    (addr, rx)
}

struct PlainHttp {
    addr: SocketAddr,
    calls: Cell<usize>,
}

impl Transport for PlainHttp {
    fn post(&self, host: &str, port: u16, path: &str, headers: &[(String, String)], body: &[u8]) -> Result<u16, SendError> {
        self.calls.set(self.calls.get() + 1);
        let net = |e: std::io::Error| SendError::Network(e.to_string());
        let mut s = TcpStream::connect(self.addr).map_err(net)?;
        let mut req = format!("POST {path} HTTP/1.1\r\nHost: {host}:{port}\r\n");
        for (k, v) in headers {
            req.push_str(&format!("{k}: {v}\r\n"));
        }
        req.push_str("Connection: close\r\n\r\n");
        s.write_all(req.as_bytes()).map_err(net)?;
        s.write_all(body).map_err(net)?;
        let mut resp = String::new();
        s.read_to_string(&mut resp).map_err(net)?;
        resp.split(' ').nth(1).and_then(|c| c.parse().ok()).ok_or_else(|| SendError::Network("bad response".into()))
    }
}

#[test]
fn send_against_a_local_fake_push_service() {
    let (ua_priv, ua_pub) = webpush::generate_key();
    let (vapid_priv, vapid_pub) = webpush::generate_key();
    let auth = auth_secret();
    let (addr, rx) = fake_push_service(ua_priv, auth.clone());
    let fake = PlainHttp { addr, calls: Cell::new(0) };
    let payload = br#"{"tag":"bill","title":"x"}"#;
    let topic = "a-topic-that-is-longer-than-thirty-two-chars";

    for code in [201u16, 404, 410, 429, 500] {
        let endpoint = format!("https://web.push.apple.com/s/{code}?x=1");
        let st = webpush::send(&endpoint, &ua_pub, &auth, payload, &vapid_priv, webpush::DEFAULT_SUB, 3600, "high", Some(topic), &fake);
        assert_eq!(st, Ok(code));
        let got = rx.recv().unwrap();
        assert_eq!(got.path, format!("/s/{code}?x=1"));
        assert_eq!(got.payload.as_deref(), Ok(&payload[..]));
        assert_eq!(got.body_len, 86 + 257 + 16);
        let names: Vec<&str> = got.headers.iter().map(|(k, _)| k.as_str()).collect();
        assert_eq!(names, ["TTL", "Urgency", "Content-Encoding", "Content-Type", "Content-Length", "Authorization", "Topic"]);
        let value = |k: &str| got.headers.iter().find(|(n, _)| n == k).unwrap().1.clone();
        assert_eq!((value("TTL"), value("Urgency"), value("Content-Encoding")), ("3600".into(), "high".into(), "aes128gcm".into()));
        assert_eq!(value("Content-Type"), "application/octet-stream");
        assert_eq!(value("Topic"), &topic[..32]);
        assert_eq!(vapid_parts(&value("Authorization")).3, vapid_pub);
    }
    let st = webpush::send("https://web.push.apple.com/s/201", &ua_pub, &auth, payload, &vapid_priv, "mailto:x@y.invalid", 60, "normal", None, &fake);
    assert_eq!(st, Ok(201));
    assert!(!rx.recv().unwrap().headers.iter().any(|(k, _)| k == "Topic"));
    let calls = fake.calls.get();

    let bad_vapid = webpush::b64u(&[1u8; 31]);
    let refused = webpush::send("http://web.push.apple.com/s/201", "x", "y", payload, &bad_vapid, "", 60, "normal", None, &fake);
    assert_eq!(refused, Err(SendError::Refused("endpoint must be https".into())));
    let bad_keys = webpush::send("https://web.push.apple.com/s/201", "x", &auth, payload, &bad_vapid, "", 60, "normal", None, &fake);
    assert!(matches!(bad_keys, Err(SendError::BadKeys(_))), "{bad_keys:?}");
    let not_on_curve = webpush::b64u(&[4u8; 65]);
    let bad_point = webpush::send("https://web.push.apple.com/s/201", &not_on_curve, &auth, payload, &vapid_priv, "", 60, "normal", None, &fake);
    assert!(matches!(bad_point, Err(SendError::BadKeys(_))), "{bad_point:?}");
    let unavailable = webpush::send("https://web.push.apple.com/s/201", &ua_pub, &auth, payload, &bad_vapid, "", 60, "normal", None, &fake);
    assert_eq!(unavailable, Err(SendError::Unavailable("the VAPID key is not a 32-byte P-256 scalar".into())));
    assert_eq!(fake.calls.get(), calls);

    let closed = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap();
    let down = PlainHttp { addr: closed, calls: Cell::new(0) };
    let st = webpush::send("https://web.push.apple.com/s/201", &ua_pub, &auth, payload, &vapid_priv, "", 60, "normal", None, &down);
    assert!(matches!(st, Err(SendError::Network(_))), "{st:?}");
}

#[test]
fn endpoint_allowlist_and_public_addresses() {
    for (ok, host, path) in [
        ("https://web.push.apple.com/3/device/x", "web.push.apple.com", "/3/device/x"),
        ("HTTPS://Web.Push.Apple.COM:443/x?y=1#frag", "web.push.apple.com", "/x?y=1"),
        ("https://fcm.googleapis.com", "fcm.googleapis.com", "/"),
        ("https://api.push.apple.com?t=1", "api.push.apple.com", "/?t=1"),
        ("https://wns2-par02p.notify.windows.com/w/?token=x", "wns2-par02p.notify.windows.com", "/w/?token=x"),
        ("https://updates.push.services.mozilla.com:/wpush/v2/x", "updates.push.services.mozilla.com", "/wpush/v2/x"),
    ] {
        assert_eq!(webpush::check_endpoint(ok), Ok((host.to_string(), 443, path.to_string())), "{ok}");
    }
    for (bad, why) in [
        ("http://web.push.apple.com/x", "endpoint must be https"),
        ("https://web.push.apple.com:8443/x", "endpoint must use port 443"),
        ("https://web.push.apple.com:44a/x", "bad port"),
        ("https://web.push.apple.com:99999/x", "bad port"),
        ("https://user@push.example/x", "endpoint must not carry user info"),
        ("https://u:p@push.example/x", "endpoint must not carry user info"),
        ("https://17.253.144.10/x", "endpoint must be a push service name, not an address"),
        ("https://[2620:149::1]/x", "endpoint must be a push service name, not an address"),
        ("https://push.apple.com/x", "not a known push service"),
        ("https://web.push.apple.com.evil.example/x", "not a known push service"),
        ("https://evilpush.apple.com/x", "not a known push service"),
        ("https://example.com/x", "not a known push service"),
        ("https://web.push.apple.com/a b", "bad endpoint"),
        ("https://[::1/x", "bad endpoint"),
        ("https://[web.push.apple.com]/x", "bad endpoint"),
    ] {
        assert_eq!(webpush::check_endpoint(bad).unwrap_err().0, why, "{bad}");
    }
    assert_eq!(webpush::check_endpoint(&format!("https://web.push.apple.com/{}", "x".repeat(1024))).unwrap_err().0, "bad endpoint");
    assert!(webpush::host_allowed("WEB.push.apple.com.") && !webpush::host_allowed(".push.apple.com"));
    assert!(webpush::valid_auth(&auth_secret()) && !webpush::valid_auth(UA_PUBLIC) && !webpush::valid_public_key(AUTH));

    for (ip, global) in [
        ("8.8.8.8", true),
        ("17.253.144.10", true),
        ("192.0.0.9", true),
        ("10.1.2.3", false),
        ("127.0.0.1", false),
        ("169.254.169.254", false),
        (&std::net::Ipv4Addr::new(100, 127, 255, 254).to_string(), false),
        ("172.16.0.1", false),
        ("192.168.1.1", false),
        ("203.0.113.5", false),
        ("0.0.0.0", false),
        ("240.0.0.1", false),
        ("224.0.0.251", false),
        ("2001:4860:4860::8888", true),
        ("::ffff:8.8.8.8", true),
        ("64:ff9b::808:808", true),
        ("::1", false),
        ("::", false),
        ("fc00::1", false),
        ("fd12::1", false),
        ("fe80::1", false),
        ("fec0::1", false),
        ("ff02::1", false),
        ("2001:db8::1", false),
        ("::ffff:10.0.0.1", false),
        ("64:ff9b::a00:1", false),
    ] {
        assert_eq!(webpush::is_global(ip.parse::<IpAddr>().unwrap()), global, "{ip}");
    }
    assert_eq!(
        webpush::resolve_public("localhost", 443),
        Err(SendError::Refused("the push service resolved to a non-public address".into()))
    );
    assert_eq!(
        webpush::Https.post("localhost", 443, "/", &[], b""),
        Err(SendError::Refused("not a known push service".into()))
    );
}
