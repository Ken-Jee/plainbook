use super::R;
use crate::hub::Hub;

pub(crate) fn tx<T>(hub: &Hub, join: bool, f: impl FnOnce() -> R<T>) -> R<T> {
    let own = !(join && !hub.hub.is_autocommit());
    if own {
        hub.hub.execute_batch("BEGIN IMMEDIATE")?;
    }
    let mut res = f();
    if own {
        res = res.and_then(|v| Ok(hub.hub.execute_batch("COMMIT").map(|_| v)?));
        if res.is_err()
            && let Err(e) = hub.hub.execute_batch("ROLLBACK")
        {
            res = Err(e.into());
        }
    }
    hub.bump();
    res
}
