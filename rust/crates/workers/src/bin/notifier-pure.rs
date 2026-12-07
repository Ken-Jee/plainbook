use serde_json::{Value, json};
use std::{
    cell::{Cell, RefCell},
    io::{self, BufRead},
};
use views::py::Get;

struct FakeTransport {
    response: Option<u16>,
    calls: Cell<usize>,
}
impl workers::webpush::Transport for FakeTransport {
    fn post(
        &self,
        _host: &str,
        _port: u16,
        _path: &str,
        _headers: &[(String, String)],
        _body: &[u8],
    ) -> Result<u16, workers::webpush::SendError> {
        self.calls.set(self.calls.get() + 1);
        self.response
            .ok_or_else(|| workers::webpush::SendError::Network("synthetic failure".into()))
    }
}
fn main() {
    for line in io::stdin().lock().lines() {
        let result = (|| -> Result<Value, String> {
            let request: Value = serde_json::from_str(&line.map_err(|e| e.to_string())?)
                .map_err(|e| e.to_string())?;
            let cfg = hub_store::config::Config::from_env()?;
            let mut hub = workers::hub::Hub::open(cfg).map_err(|e| e.to_string())?;
            let now = workers::clock::Now {
                unix_us: request.i("seconds") * 1_000_000,
                off: request.i("offset"),
            };
            let sent = RefCell::new(Vec::<Value>::new());
            let response = request.at("status").as_u64().map(|s| s as u16);
            let transport = FakeTransport {
                response,
                calls: Cell::new(0),
            };
            let post = |url: &str, body: &[u8]| {
                sent.borrow_mut()
                    .push(json!({"url":url,"body":serde_json::from_slice::<Value>(body).unwrap()}));
                response.ok_or(())
            };
            if request.s("operation") == "trial" {
                let rows = rebuild::store::rows(&hub.hub,
                    "SELECT id,label,state,active,trial_state,trial_ends_on FROM bills WHERE trial_state='confirmed' AND active=1",
                    []).map_err(|e| e.to_string())?;
                let mut sender = workers::notifier::Sender::from_config(&hub.cfg, &hub.hub)?;
                let no_notifier = sender.name == "none";
                let mut send = |event: &workers::trialpush::Due| {
                    sender.send_with(
                        &event.title,
                        &event.body,
                        request.at("url").as_str(),
                        &transport,
                        &post,
                    )
                };
                let mut result = workers::trialpush::run(
                    &rows,
                    &hub.cfg.data_dir,
                    &now.naive(),
                    &mut send,
                    request.at("dry_run").as_bool().unwrap_or(false) || no_notifier,
                )
                .map_err(|e| e.to_string())?;
                if no_notifier {
                    result.insert("notifier".into(), json!("none"));
                }
                return Ok(
                    json!({"result":result,"posted":sent.into_inner(),"push_posts":transport.calls.get()}),
                );
            }
            if request.s("operation") == "send" {
                let mut sender = workers::notifier::Sender::from_config(&hub.cfg, &hub.hub)?;
                let delivered = sender
                    .send_with(
                        request.s("title"),
                        request.s("body"),
                        request.at("url").as_str(),
                        &transport,
                        &post,
                    )
                    .map_err(|e| e.to_string())?;
                return Ok(
                    json!({"result":{"sent":delivered,"retry":sender.retry,"dropped":sender.dropped},
                    "posted":sent.into_inner(),"push_posts":transport.calls.get()}),
                );
            }
            let queued = if matches!(request.s("operation"), "queue" | "queue-only") {
                Some(workers::notify::queue(&mut hub, &now).map_err(|e| e.to_string())?)
            } else {
                None
            };
            if request.s("operation") == "queue-only" {
                return Ok(json!({"queued":queued}));
            }
            let result = workers::notify::deliver_with(&hub, &now, request.at("key").as_str(), &transport, None, &post)
                .map_err(|e| e.to_string())?;
            Ok(json!({"result":result,"queued":queued,"posted":sent.into_inner(),"push_posts":transport.calls.get()}))
        })();
        println!(
            "{}",
            match result {
                Ok(v) => v,
                Err(e) => json!({"error":e}),
            }
        );
    }
}
