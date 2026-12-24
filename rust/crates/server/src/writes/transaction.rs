use super::R;
use crate::{http::Out, hub::Hub};
use sha2::{Digest, Sha256};

/// The answers of the newest saves that came with a key, one row each in `settings`.
const KEPT: i64 = 200;
/// They repeat what the person typed, also what was deleted since, so none stays longer than a day.
pub(crate) const OLD: &str = "DELETE FROM settings WHERE key LIKE 'once:%' AND value < strftime('%Y-%m-%dT%H:%M:%S','now','-1 day')";

/// A form sends one random key with every try of the same save. The first answer is kept in the same transaction as what
/// was saved, so a second try, also after a restart, gets that answer and adds nothing. A refused try keeps nothing.
pub(crate) fn once(hub: &mut Hub, who: &str, key: &str, asked: &str, f: impl FnOnce(&mut Hub) -> Out) -> Out {
    let sha = |text: String| crate::auth::hex(&Sha256::digest(text));
    let (name, asked) = (format!("once:{}", sha(format!("{who}\n{key}"))), sha(asked.into()));
    let save = |hub: &mut Hub| -> R<Out> {
        hub.hub.execute_batch("BEGIN IMMEDIATE")?;
        if let Some(kept) = views::db::get_setting(&hub.hub, &name)? {
            let mut kept = kept.splitn(4, '\n').skip(1);
            let same = kept.next() == Some(&asked);
            return Ok(match (kept.next().and_then(|s| s.parse().ok()), kept.next()) {
                (Some(status), Some(body)) if same => Out::new(status, body.to_owned(), crate::http::JSON),
                _ => Out::error(422, "Your first try was already saved, before this change. Close this and open it from the list to change it."),
            });
        }
        let out = f(hub);
        if (200..300).contains(&out.status) {
            super::set_setting(hub, &name, &format!("{}\n{asked}\n{}\n{}", super::now(), out.status, String::from_utf8_lossy(&out.body)))?;
            hub.hub.execute(OLD, [])?;
            hub.hub.execute("DELETE FROM settings WHERE key LIKE 'once:%' AND rowid NOT IN \
                (SELECT rowid FROM settings WHERE key LIKE 'once:%' ORDER BY rowid DESC LIMIT ?)", [KEPT])?;
            hub.hub.execute_batch("COMMIT")?;
        }
        Ok(out)
    };
    let out = save(hub).unwrap_or_else(crate::http::fail);
    if !hub.hub.is_autocommit() {
        let _ = hub.hub.execute_batch("ROLLBACK");
    }
    hub.bump();
    out
}

pub(crate) fn tx<T>(hub: &Hub, join: bool, f: impl FnOnce() -> R<T>) -> R<T> {
    let own = !(join && !hub.hub.is_autocommit());
    if own {
        hub.hub.execute_batch("BEGIN IMMEDIATE")?;
    }
    let mut res = f();
    if own {
        res = res.and_then(|v| Ok(hub.hub.execute_batch("COMMIT").map(|_| v)?));
        // A full disk ends the transaction by itself: its own error is the one to show.
        if res.is_err()
            && !hub.hub.is_autocommit()
            && let Err(e) = hub.hub.execute_batch("ROLLBACK")
        {
            res = Err(e.into());
        }
    }
    hub.bump();
    res
}
