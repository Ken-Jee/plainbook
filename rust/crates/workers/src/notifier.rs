use crate::{PyErr, notify, webpush};
use hub_store::config::Config;
use rusqlite::{Connection, params};
use serde_json::{Value, json};

type Result<T> = std::result::Result<T, PyErr>;

enum Target {
    None,
    Webhook(String),
    Webpush { key: String, subject: String },
}

pub struct Sender<'a> {
    conn: &'a Connection,
    target: Target,
    pub name: String,
    pub retry: bool,
    pub dropped: i64,
}

pub struct Delivery {
    pub delivered: bool,
    pub retry: bool,
    pub dropped: i64,
}

pub struct Options<'a> {
    pub ttl: i64,
    pub topic: Option<&'a str>,
    pub last_ok_at: Option<&'a str>,
}

pub fn send_devices(
    conn: &Connection,
    payload: &Value,
    key: &str,
    subject: &str,
    options: Options<'_>,
    transport: &dyn webpush::Transport,
) -> Result<Delivery> {
    let mut statement =
        conn.prepare("SELECT id,endpoint,p256dh,auth FROM push_subscriptions ORDER BY id")?;
    let subscriptions = statement
        .query_map([], |row| {
            Ok((
                row.get::<_, i64>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })?
        .collect::<std::result::Result<Vec<_>, _>>()?;
    drop(statement);
    let mut result = Delivery {
        delivered: false,
        retry: false,
        dropped: 0,
    };
    let payload = views::json::dumps(payload);
    for (id, endpoint, public, auth) in subscriptions {
        let response = webpush::send(
            &endpoint,
            &public,
            &auth,
            &payload,
            key,
            subject,
            options.ttl,
            "normal",
            options.topic,
            transport,
        );
        match response {
            Err(webpush::SendError::Refused(_)) => {
                conn.execute("DELETE FROM push_subscriptions WHERE id=?", [id])?;
                result.dropped += 1;
            }
            Err(webpush::SendError::Network(_)) => {
                conn.execute(
                    "UPDATE push_subscriptions SET last_status=0 WHERE id=?",
                    [id],
                )?;
                result.retry = true;
            }
            Err(webpush::SendError::BadKeys(_)) => {
                conn.execute(
                    "UPDATE push_subscriptions SET failures=failures+1,last_status=0 WHERE id=?",
                    [id],
                )?;
            }
            Err(webpush::SendError::Unavailable(message)) => {
                return Err(PyErr("PushUnavailable", message));
            }
            Ok(status @ 200..=202) => {
                conn.execute("UPDATE push_subscriptions SET last_ok_at=?,last_status=?,failures=0 WHERE id=?",
                             params![options.last_ok_at, status, id])?;
                result.delivered = true;
            }
            Ok(404 | 410) => {
                conn.execute("DELETE FROM push_subscriptions WHERE id=?", [id])?;
                result.dropped += 1;
            }
            Ok(status) if status == 429 || status >= 500 => {
                conn.execute(
                    "UPDATE push_subscriptions SET last_status=? WHERE id=?",
                    params![status, id],
                )?;
                result.retry = true;
            }
            Ok(status) => {
                conn.execute(
                    "UPDATE push_subscriptions SET failures=failures+1,last_status=? WHERE id=?",
                    params![status, id],
                )?;
            }
        }
    }
    result.dropped += conn.execute(
        "DELETE FROM push_subscriptions WHERE failures>=?",
        [notify::DROP_AFTER],
    )? as i64;
    Ok(result)
}

impl<'a> Sender<'a> {
    pub fn from_config(cfg: &Config, conn: &'a Connection) -> std::result::Result<Self, String> {
        let name = cfg.notifier.trim().to_lowercase();
        let target = match name.as_str() {
            "none" => Target::None,
            "webhook" => {
                let url = hub_store::config::secret("MONEYHUB_NOTIFY_WEBHOOK_URL")?
                    .ok_or("MONEYHUB_NOTIFY_WEBHOOK_URL is not set")?;
                notify::webhook_url(&url)?;
                Target::Webhook(url)
            }
            "webpush" => Target::Webpush {
                key: hub_store::config::secret("MONEYHUB_VAPID_KEY")?.unwrap_or_default(),
                subject: hub_store::config::secret("MONEYHUB_PUSH_SUB")?
                    .unwrap_or_else(|| webpush::DEFAULT_SUB.into()),
            },
            _ => {
                return Err(format!(
                    "unknown notifier '{name}'; choose none, webpush or webhook"
                ));
            }
        };
        Ok(Self {
            conn,
            target,
            name,
            retry: false,
            dropped: 0,
        })
    }

    pub fn send_with(
        &mut self,
        title: &str,
        body: &str,
        url: Option<&str>,
        transport: &dyn webpush::Transport,
        post: &notify::WebhookPost<'_>,
    ) -> Result<bool> {
        self.retry = false;
        self.dropped = 0;
        match &self.target {
            Target::None => Ok(false),
            Target::Webhook(endpoint) => {
                let payload =
                    views::json::dumps_spaced(&json!({"title": title, "body": body, "url": url}));
                match post(endpoint, payload.as_bytes()) {
                    Ok(status) => {
                        self.retry = status == 429 || status >= 500;
                        Ok((200..300).contains(&status))
                    }
                    Err(()) => {
                        self.retry = true;
                        Ok(false)
                    }
                }
            }
            Target::Webpush { key, subject } => {
                let sent = send_devices(
                    self.conn,
                    &json!({"title": title, "body": body, "url": url, "tag": null, "ts": null}),
                    key,
                    subject,
                    Options {
                        ttl: webpush::TTL_S,
                        topic: None,
                        last_ok_at: None,
                    },
                    transport,
                )?;
                self.retry = sent.retry;
                self.dropped = sent.dropped;
                Ok(sent.delivered)
            }
        }
    }
}
