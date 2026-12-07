
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::process::Command;
use workers::clock::Now;
use workers::hub::Hub;
use workers::notify;
use workers::webpush::{self, SendError, Transport};

fn repo() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..").canonicalize().unwrap()
}

struct Scripted(HashMap<String, String>);

impl Transport for Scripted {
    fn post(&self, _host: &str, _port: u16, path: &str, _headers: &[(String, String)], _body: &[u8]) -> Result<u16, SendError> {
        match self.0[path].as_str() {
            "oserr" => Err(SendError::Network("down".into())),
            s => Ok(s.parse().unwrap()),
        }
    }
}

const PY: &str = r#"
import json, sys
sys.path.insert(0, sys.argv[1])
from datetime import datetime
from moneyhub_oss import notify
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
script = json.loads(sys.argv[2])
def transport(host, port, path, headers, body):
    s = script[path]
    if s == "oserr":
        raise OSError("down")
    return int(s)
hub = Hub(Config())
for now in sys.argv[4:]:
    print(json.dumps(notify.deliver(hub, datetime.fromisoformat(now).astimezone(), sys.argv[3] or None, transport)))
"#;

fn store(tmp: &Path, name: &str, template: &Path) -> PathBuf {
    let dest = tmp.join(name);
    assert!(Command::new("cp").arg("-a").arg(template).arg(&dest).status().unwrap().success());
    dest
}

fn env(cmd: &mut Command, store: &Path) {
    cmd.env("MONEYHUB_BANK_DB", store.join("money.sqlite"))
        .env("MONEYHUB_DATA_DIR", store.join("hub"))
        .env("MONEYHUB_NOTIFIER", "webpush")
        .env("MONEYHUB_TODAY", "2026-10-24")
        .env("TZ", "America/New_York");
}

fn tables(store: &Path) -> String {
    let c = rusqlite::Connection::open(store.join("hub/hub.sqlite")).unwrap();
    let mut out = String::new();
    for sql in ["SELECT key, kind, state, sent_at, attempts FROM push_events ORDER BY key",
                "SELECT id, endpoint, last_ok_at, last_status, failures FROM push_subscriptions ORDER BY id"] {
        let mut st = c.prepare(sql).unwrap();
        let n = st.column_count();
        let rows = st.query_map([], |r| Ok((0..n).map(|i| format!("{:?}", r.get_ref(i).unwrap())).collect::<Vec<_>>().join("|"))).unwrap();
        for r in rows {
            out += &r.unwrap();
            out.push('\n');
        }
    }
    let public = std::fs::read_to_string(store.join("hub/vapid-public.txt")).unwrap_or_default();
    out + &public
}

fn seed(store: &Path, ua_pub: &str, ua_auth: &str, vapid_pub: &str, prefs: &str) {
    let c = rusqlite::Connection::open(store.join("hub/hub.sqlite")).unwrap();
    let subs = [("s201", ua_pub, vapid_pub, 0), ("s404", ua_pub, vapid_pub, 0), ("s429", ua_pub, vapid_pub, 0),
                ("s500", ua_pub, vapid_pub, 4), ("s400", ua_pub, vapid_pub, 4), ("oserr", ua_pub, vapid_pub, 0),
                ("badkey", "BAAA", vapid_pub, 0), ("old", ua_pub, "OTHERKEY", 0), ("s410", ua_pub, vapid_pub, 0)];
    for (i, (path, p256, vp, fails)) in subs.iter().enumerate() {
        let host = if i == 2 { "fcm.googleapis.com" } else { "web.push.apple.com" };
        c.execute("INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, device, created_at, failures) VALUES(?,?,?,?,?,?,?)",
                  rusqlite::params![format!("https://{host}/{path}"), p256, ua_auth, vp, "phone", "2026-10-01T00:00:00+00:00", fails]).unwrap();
    }
    c.execute("INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, device, created_at) VALUES(?,?,?,?,?,?)",
              rusqlite::params!["http://web.push.apple.com/plain", ua_pub, ua_auth, vapid_pub, "phone", "2026-10-01T00:00:00+00:00"]).unwrap();
    let events = [("test:1", "test", "2026-10-24T12:00:00+00:00", "2026-10-25T03:00:00+00:00"),
                  ("bill:2026-10-25", "bill", "2026-10-24T12:00:00+00:00", "2026-10-25T02:00:00+00:00"),
                  ("unusual:a", "unusual", "2026-10-24T11:00:00+00:00", "2026-10-26T11:00:00+00:00"),
                  ("unusual:b", "unusual", "2026-10-24T11:00:00+00:00", "2026-10-26T10:00:00+00:00"),
                  ("recap:2026-W43", "recap", "2026-10-24T12:00:00+00:00", "2026-10-25T02:00:00+00:00"),
                  ("old:x", "unusual", "2026-10-20T11:00:00+00:00", "2026-10-21T11:00:00+00:00"),
                  ("weird:y", "weird", "2026-10-24T11:00:00+00:00", "2026-10-26T11:00:00+00:00"),
                  ("later:z", "unusual", "2026-10-25T11:00:00+00:00", "2026-10-27T11:00:00+00:00")];
    for (key, kind, nb, exp) in events {
        c.execute("INSERT INTO push_events(key, kind, title, body, body_private, url, created_at, not_before, expires_at) VALUES(?,?,?,?,?,?,?,?,?)",
                  rusqlite::params![key, kind, "T", "Body −$1", "Private", "#/home", nb, nb, exp]).unwrap();
    }
    c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('push.prefs', ?)", [prefs]).unwrap();
}

#[test]
fn deliver_matches_python() {
    unsafe { std::env::set_var("TZ", "America/New_York") };
    let tmp = PathBuf::from(std::env::var("REPLAY_TMP").unwrap_or("/tmp".into())).join(format!("e1-deliver-{}", std::process::id()));
    std::fs::create_dir_all(&tmp).unwrap();
    let template = tmp.join("demo");
    let ok = Command::new("python3").arg("tools/native_fixture.py").arg(&template).current_dir(repo()).output().unwrap();
    assert!(ok.status.success(), "{}", String::from_utf8_lossy(&ok.stderr));
    let (key, public) = webpush::generate_key();
    let (_, ua_pub) = webpush::generate_key();
    let ua_auth = webpush::b64u(&[7u8; 16]);
    let script: HashMap<String, String> = ["s201", "s404", "s429", "s500", "s400", "oserr", "badkey", "old", "s410"]
        .iter()
        .map(|p| (format!("/{p}"), p.trim_start_matches('s').to_string()))
        .collect();
    let json_script = format!("{{{}}}", script.iter().map(|(k, v)| format!("\"{k}\": \"{v}\"")).collect::<Vec<_>>().join(", "));
    let day = ["2026-10-24T09:00:00", "2026-10-24T09:30:00", "2026-10-24T10:00:00", "2026-10-24T22:30:00"];
    let night = ["2026-10-24T22:00:00", "2026-10-25T06:59:00", "2026-10-25T07:00:00"];
    let rounds = [(r#"{"amounts": false}"#, Some(key.as_str()), &day[..]), (r#"{"unusual": false, "bill": true}"#, Some(key.as_str()), &day[..]),
                  ("{}", None, &day[..]), ("{}", Some("AAAA"), &day[..]), ("{}", Some(key.as_str()), &night[..])];
    for (round, (prefs, keyed, nows)) in rounds.into_iter().enumerate() {
        let (a, b) = (store(&tmp, &format!("a{round}"), &template), store(&tmp, &format!("b{round}"), &template));
        for s in [&a, &b] {
            seed(s, &ua_pub, &ua_auth, &public, prefs);
            if round == 1 {
                std::fs::write(s.join("hub/vapid-public.txt"), "BOLDOLDOLD\n").unwrap();
            }
        }
        let mut py = Command::new("python3");
        py.arg("-I").arg("-c").arg(PY).arg(repo()).arg(&json_script).arg(keyed.unwrap_or("")).args(nows.iter());
        env(&mut py, &a);
        let out = py.output().unwrap();
        assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
        let py_lines: Vec<String> = String::from_utf8(out.stdout).unwrap().lines().map(str::to_string).collect();

        let mut cfg = hub_store::config::Config::from_env().unwrap();
        cfg.money_db = b.join("money.sqlite");
        cfg.notifier = "webpush".into();
        cfg.data_dir = b.join("hub");
        hub_store::hubdb::open(&cfg.hub_db(), true).unwrap();
        let hub = Hub::open(cfg).unwrap();
        let transport = Scripted(script.clone());
        let mut rs_lines = vec![];
        for now in nows.iter().copied() {
            let day = money_core::Day::parse_iso(&now[..10]).unwrap();
            let (h, m) = (now[11..13].parse().unwrap(), now[14..16].parse().unwrap());
            let r = notify::deliver(&hub, &Now::local(day, h, m, 0), keyed, &transport, None).unwrap();
            rs_lines.push(views::json::dumps_spaced(&serde_json::Value::Object(r)));
        }
        drop(hub);
        assert_eq!(py_lines, rs_lines, "round {round}");
        assert_eq!(tables(&a), tables(&b), "round {round}");
    }
}
