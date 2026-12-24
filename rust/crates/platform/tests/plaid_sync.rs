//! The whole Plaid sync against a small fake server on this machine. One test, because it sets the environment.
use platform::{bank::Store, credentials::TokenCipher};
use serde_json::{Value, json};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;

fn answer(path: &str, token: &str) -> Value {
    match path {
        "/item/get" => json!({"item":{"item_id":token,"institution_name":token,"error":null},"status":null}),
        "/accounts/get" => json!({"accounts":[{"account_id":format!("acc-{token}"),"name":"Checking","balances":{"current":10}}]}),
        _ => json!({"added":[{"transaction_id":format!("t-{token}"),"account_id":format!("acc-{token}"),"date":"2030-06-01","amount":4}],
            "modified":[],"removed":[],"has_more":false,"next_cursor":"c"}),
    }
}

#[test]
fn one_bank_that_cannot_be_saved_does_not_stop_the_next() {
    let server = TcpListener::bind("127.0.0.1:0").unwrap();
    let url = format!("http://{}", server.local_addr().unwrap());
    std::thread::spawn(move || {
        for stream in server.incoming() {
            let mut stream = BufReader::new(stream.unwrap());
            let (mut path, mut size) = (String::new(), 0);
            loop {
                let mut line = String::new();
                stream.read_line(&mut line).unwrap();
                if path.is_empty() {
                    path = line.split(' ').nth(1).unwrap().to_owned();
                } else if let Some(n) = line.to_lowercase().strip_prefix("content-length:") {
                    size = n.trim().parse().unwrap();
                } else if line.trim().is_empty() {
                    break;
                }
            }
            let mut body = vec![0; size];
            stream.read_exact(&mut body).unwrap();
            let body: Value = serde_json::from_slice(&body).unwrap();
            let out = answer(&path, body["access_token"].as_str().unwrap()).to_string();
            write!(stream.get_mut(), "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{out}", out.len()).unwrap();
        }
    });
    let key = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY=";
    for (name, value) in [("PLAID_ENV", "sandbox"), ("PLAID_CLIENT_ID", "5f0e1d2c3b4a596877665544"), ("PLAID_SECRET", "0a1b2c3d4e5f60718293a4b5c6d7e8"),
                          ("MONEYHUB_BANK_KEY", key), ("MONEYHUB_TEST_PLAID_URL", &url), ("MONEYHUB_TEST_LOOPBACK_BANKS", "1")] {
        unsafe { std::env::set_var(name, value) }
    }
    let dir = std::env::temp_dir().join(platform::random_token("plaid-").unwrap());
    let path = dir.join("bank.sqlite");
    let store = Store::open(&path).unwrap();
    let cipher = TokenCipher::from_env().unwrap();
    for bank in ["a", "b"] {
        store.upsert_item(&json!({"item_id":bank,"env":"sandbox","token_item":cipher.encrypt(bank).unwrap()})).unwrap();
    }
    store.db.execute_batch("CREATE TRIGGER t BEFORE INSERT ON transactions WHEN NEW.item_id='a' BEGIN SELECT RAISE(ABORT,'full'); END").unwrap();
    assert_eq!(platform::plaid_source::sync(&path).unwrap()["added"], 1);
    let list = |sql: &str| store.db.prepare(sql).unwrap().query_map([], |r| r.get::<_, String>(0)).unwrap().map(|r| r.unwrap()).collect::<Vec<_>>();
    assert_eq!(list("SELECT transaction_id FROM transactions"), ["t-b"]);
    assert_eq!(list("SELECT account_id FROM accounts"), ["acc-b"], "nothing of the first bank is half saved");
    assert_eq!(list("SELECT item_id || ok || coalesce(error_code,'') FROM sync_runs ORDER BY id"), ["a0SAVE_FAILED", "b1"]);
    drop(store);
    std::fs::remove_dir_all(dir).unwrap();
}
