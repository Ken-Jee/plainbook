use crate::{Result, bank::{DAY_REQUESTS, Store}, credentials::TokenCipher, net, sources};
use base64::{Engine, engine::general_purpose::URL_SAFE};
use money_core::Day;
use rusqlite::params;
use serde_json::{Value, json};
use std::{collections::{BTreeMap, BTreeSet}, path::Path};
use views::py::Get;

const HISTORY_DAYS: i32 = 730;
const OVERLAP_DAYS: i32 = 7;
const WINDOW_DAYS: i32 = sources::SIMPLEFIN_WINDOW;
/// A hold the bank still lists after this long no longer widens the request.
const HOLD_DAYS: i32 = 80;
/// Two years take 17 requests and SimpleFIN allows 24 a day. A new account gets 13 months at once and the rest over
/// the next syncs. The last ten of a day are kept for new charges, so ten more syncs still work.
const FIRST_REQUESTS: usize = 9;
const LATER_REQUESTS: usize = 5;
const KEPT_REQUESTS: usize = 10;
/// A charge can take the place of a hold this many days later.
const FOLLOW_DAYS: i32 = 90;
/// One that comes at a later sync than the one the hold went at must post within this many days of that.
const LATE_DAYS: i32 = 7;
const SAVED: &str = "Your saved data is unchanged.";
/// Another access URL can list the same accounts, so look at every SimpleFIN account we have.
const OURS: &str = "item_id IN (SELECT item_id FROM items WHERE env='simplefin')";
pub fn decode_token(raw: &str) -> Result<String> {
    let raw = raw.trim();
    if raw.is_empty() || raw.len() > 4096 || raw.chars().any(char::is_whitespace) {
        return Err("the SimpleFIN setup token is malformed".into());
    }
    let padded = format!("{raw}{}", "=".repeat((4 - raw.len() % 4) % 4));
    let bytes = URL_SAFE
        .decode(padded)
        .map_err(|_| "the SimpleFIN setup token is not base64")?;
    let url = String::from_utf8(bytes).map_err(|_| "the SimpleFIN setup token is not base64")?;
    if !url.starts_with("https://") && !url.starts_with("http://") {
        return Err("the SimpleFIN setup token does not decode to a claim URL".into());
    }
    Ok(url)
}
pub fn item_id(access: &str) -> Result<String> {
    let (base, _) = net::simplefin_parts(access).map_err(|e| e.to_string())?;
    Ok(format!("sfn_{}", &crate::hash(base)[..16]))
}
fn today() -> Result<Day> {
    let days = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_err(|_| "clock before epoch")?
        .as_secs()
        / 86400;
    Day::from_ordinal(719163 + days as i32).map_err(|e| e.to_string())
}
pub fn sync(path: &Path) -> Result<Value> {
    let direct = crate::secret("MONEYHUB_SIMPLEFIN_ACCESS_URL")?;
    let setup = crate::secret("MONEYHUB_SIMPLEFIN_SETUP_TOKEN")?;
    let missing = "simplefin: set MONEYHUB_SIMPLEFIN_SETUP_TOKEN or MONEYHUB_SIMPLEFIN_ACCESS_URL in the sync process";
    if direct.is_none() && setup.is_none() && !path.is_file() {
        return Err(missing.into());
    }
    let store = Store::open(path)?;
    let cipher = TokenCipher::from_env()?;
    let direct = match direct {
        None if setup.is_none() => crate::setup::load(&store, &cipher, "simplefin")?.map(|s| s.s("access_url").to_string()),
        direct => direct,
    };
    let row: Option<(String, String)> = store
        .db
        .query_row(
            "SELECT item_id,token_item FROM items WHERE env='simplefin' ORDER BY item_id LIMIT 1",
            [],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .ok();
    let mut id = if let Some(direct) = &direct {
        Some(item_id(direct)?)
    } else {
        row.as_ref().map(|r| r.0.clone())
    };
    let started = crate::now();
    let access = if let Some(direct) = &direct {
        direct.clone()
    } else if let Some((item, blob)) = &row {
        match cipher.decrypt(blob) {
            Ok(access) => access,
            Err(e) => {
                store.record_run(item, &started, false, None, Some("TOKEN_UNREADABLE"))?;
                return Err(e);
            }
        }
    } else {
        let token = setup.ok_or(missing)?;
        net::simplefin_claim(&decode_token(&token)?).map_err(|e| e.to_string())?
    };
    if id.is_none() {
        id = Some(item_id(&access)?);
    }
    let item = id.unwrap();
    if direct.is_none() && row.is_none() {
        store.upsert_item(
            &json!({"item_id":item,"env":"simplefin","token_item":cipher.encrypt(&access)?}),
        )?;
    }
    let today = today()?;
    let holds = views::db::rows(
        &store.db,
        &format!("SELECT transaction_id,account_id,max(date,coalesce(authorized_date,date)) AS date,amount_cents,name,updated_at FROM transactions WHERE {OURS} AND pending=1 ORDER BY 3 DESC,transaction_id"),
        [],
    ).map_err(|e| e.to_string())?.into_iter().map(Value::Object).filter(|h| Day::parse_iso(h.s("date")).is_ok()).collect::<Vec<_>>();
    let went = views::db::rows(&store.db, "SELECT transaction_id,account_id,date,amount_cents,name,went FROM simplefin_holds ORDER BY date DESC,transaction_id", [])
        .map_err(|e| e.to_string())?.into_iter().map(Value::Object).collect::<Vec<_>>();
    let saved = views::db::rows(&store.db, &format!("SELECT account_id,listed_from,listed_to,
        EXISTS(SELECT 1 FROM transactions t WHERE t.account_id=accounts.account_id) AS charges FROM accounts WHERE {OURS}"), [])
        .map_err(|e| e.to_string())?.into_iter().map(|a| {
            let day = |key| Day::parse_iso(a.s(key)).ok();
            let hold = holds.iter().rfind(|h| h.s("account_id") == a.s("account_id")).and_then(|h| Day::parse_iso(h.s("date")).ok());
            (a.s("account_id").to_owned(), Saved { from: day("listed_from"), to: day("listed_to"), hold, charges: a.i("charges") != 0 })
        }).collect::<BTreeMap<_, _>>();
    let got = match read_history(&saved, today, &item, |from, to, newest, recent| {
        let at = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64);
        let (spent, clear) = store.requests_today(at).map_err(net::Error::Network)?;
        if spent >= DAY_REQUESTS && newest {
            store.count_request(at, false).map_err(net::Error::Network)?;
            return Err(net::Error::Limit(clear));
        }
        if spent >= DAY_REQUESTS - if recent { 0 } else { KEPT_REQUESTS } {
            return Ok(None);
        }
        store.count_request(at, true).map_err(net::Error::Network)?;
        let seconds = |day: Day| ((day.ordinal() as i64 - 719163) * 86400).to_string();
        let got = net::simplefin_get(&access, "/accounts", &[("start-date", seconds(from)), ("end-date", seconds(to)),
            ("pending", "1".into()), ("version", "2".into())]);
        if matches!(got, Err(net::Error::NotSent(_))) {
            store.forget_request().map_err(net::Error::Network)?;
        }
        got.map(Some)
    }) {
        Ok(got) => got,
        Err(Stop::Net(e)) => {
            store.record_run(&item, &started, false, None, Some(e.code()))?;
            return Err(format!("{e} {SAVED}"));
        }
        Err(Stop::Bank(message)) => {
            store.db.execute("INSERT INTO items(item_id,env,token_item,bank_last_failure) VALUES(?,'simplefin',?,?) ON CONFLICT(item_id) DO UPDATE SET bank_last_failure=excluded.bank_last_failure",params![item,cipher.encrypt(&access)?,crate::now()]).map_err(|e|e.to_string())?;
            store.record_run(&item, &started, false, None, Some("SIMPLEFIN_ERROR"))?;
            return Err(format!("{message} {SAVED}"));
        }
    };
    let known: Known = views::db::rows(
        &store.db,
        &format!("SELECT transaction_id,account_id,amount_cents,name,updated_at,pending_transaction_id,date FROM transactions WHERE {OURS}"),
        [],
    )
    .map_err(|e| e.to_string())?
    .into_iter()
    .map(|r| (r.s("transaction_id").to_owned(), Value::Object(r)))
    .collect();
    let became = followed(&holds, &went, &got.transactions, &known, &saved, &got.covered, today);
    let removed = gone_holds(&holds, &got.transactions, &known, &got.covered, &became);
    let mut transactions = got.transactions;
    let back: Vec<String> = became.values().chain(transactions.keys()).cloned().collect();
    let oldest = today.add_days(-(FOLLOW_DAYS as i64 + 3)).map_err(|e| e.to_string())?.iso();
    let here = sources::local_day(std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64));
    for (id, t) in &mut transactions {
        t["pending_transaction_id"] = became.get(id).map(|hold| json!(hold)).or_else(|| known.get(id).map(|k| k.at("pending_transaction_id").clone())).unwrap_or_default();
        t["date"] = json!(stored_day(t, known.get(id).map_or("", |k| k.s("date")), &here));
    }
    let (modified, added): (Vec<Value>, Vec<Value>) =
        transactions.into_values().partition(|t| known.contains_key(t.s("transaction_id")));
    let last = heard(&got.accounts, today);
    let mut accounts = got.accounts;
    for account in &mut accounts {
        let id = account.s("account_id");
        // A bank that can't sign in may resend an old balance. Keep the newer one we have.
        if got.named.contains(id) && store.db.query_row(
            "SELECT coalesce(date(max(fetched_at))>?,0) FROM balances WHERE account_id=?",
            [account.s("balance_date"), id], |r| r.get::<_, bool>(0)).map_err(|e| e.to_string())?
        {
            account["balances"] = json!({"current":null,"observed_at":null});
        }
    }
    let cursor = if got.stopped.is_empty() { Some(today.iso()) } else { store.cursor(&item)? };
    let stamp = crate::now();
    let token = cipher.encrypt(&access)?;
    let mut counts = store.transaction(|| {
        store.upsert_item(&json!({"item_id":item,"env":"simplefin","token_item":token,"institution_name":got.institution,
            "item_error_code":got.note.as_ref().map(|_| "SIMPLEFIN_BANK_ERROR"),"bank_last_success":stamp,
            "bank_last_failure":got.note.as_ref().map(|_| &stamp)}))?;
        store.upsert_accounts(&item, &accounts, &stamp)?;
        for account in &accounts {
            for table in ["accounts", "transactions"] {
                store.db.execute(&format!("UPDATE {table} SET item_id=?1 WHERE account_id=?2 AND item_id<>?1 AND {OURS}"), [&item, account.s("account_id")])
                    .map_err(|e| e.to_string())?;
            }
        }
        store.db.execute("DELETE FROM items WHERE env='simplefin' AND item_id<>? AND item_id NOT IN (SELECT item_id FROM accounts)", [&item])
            .map_err(|e| e.to_string())?;
        let counts = store.apply_sync(&item, &added, &modified, &removed, cursor.as_deref(), false)?;
        store.remember_holds(holds.iter().filter(|h| removed.iter().any(|id| id == h.s("transaction_id"))), &today.iso(), back.iter().map(String::as_str), &oldest)?;
        for (id, day) in &got.reach {
            store.db.execute("UPDATE accounts SET listed_from=?,listed_to=? WHERE account_id=?", [&day.iso(), &last.iso(), id])
                .map_err(|e| e.to_string())?;
        }
        store.record_run(&item, &started, true, Some(&counts), None)?;
        Ok(counts)
    })?;
    if let Some(note) = got.note {
        counts["note"] = json!(note);
    }
    Ok(counts)
}

/// The day to save: never one after today here for a time that has passed. A charge saved with the day it was
/// here keeps it, and one the bank gives no day keeps the day it was first seen, so neither moves later.
fn stored_day(t: &Value, before: &str, today: &str) -> String {
    let (day, own) = (t.s("date"), t.s("own_day"));
    if t.at("own_day").is_null() {
        return if Day::parse_iso(before).is_ok() { before.min(today) } else { today }.to_owned();
    }
    if !own.is_empty() && (day > today || before == own) { own } else { day }.to_owned()
}

/// The stored charges, each with when it was saved and the hold it already took over.
type Known = BTreeMap<String, Value>;
/// What is stored about one account: the days it has listed without a gap, the day of its oldest hold, and
/// whether any charge is stored.
struct Saved {
    from: Option<Day>,
    to: Option<Day>,
    hold: Option<Day>,
    charges: bool,
}
enum Stop {
    Net(net::Error),
    Bank(String),
}
#[derive(Default)]
struct History {
    accounts: Vec<Value>,
    institution: Value,
    transactions: BTreeMap<String, Value>,
    note: Option<String>,
    named: BTreeSet<String>,
    reach: BTreeMap<String, Day>,
    covered: Vec<(String, String, Option<String>)>,
    stopped: BTreeSet<String>,
}

/// Reads the newest days first, then further back only for accounts that still miss some. An account with an
/// error stays as it is and is asked again next time. `fetch` is told whether this is the newest page and whether it
/// is in the newest 44 days. It gives None once the requests for such days are used up.
fn read_history(
    saved: &BTreeMap<String, Saved>,
    today: Day,
    item: &str,
    mut fetch: impl FnMut(Day, Day, bool, bool) -> net::Result<Option<Value>>,
) -> std::result::Result<History, Stop> {
    let add = |day: Day, days: i32| day.add_days(days.into()).map_err(|e| Stop::Bank(e.to_string()));
    let (floor, end) = (add(today, -HISTORY_DAYS)?, add(today, 1)?);
    let recent = add(end, -WINDOW_DAYS)?;
    // For each account read before: the first day it has, the day to reach so that no gap is left, and the day to
    // reach for its oldest hold.
    let mut ready = BTreeMap::new();
    for (id, s) in saved {
        // A last day in the future comes from a clock that was wrong: read everything again.
        if let (Some(from), Some(to)) = (s.from, s.to) && from <= to && to <= today {
            let join = add(to, -OVERLAP_DAYS)?;
            ready.insert(id.as_str(), (from, join, join.min(s.hold.unwrap_or(to).max(add(to, -HOLD_DAYS)?))));
        }
    }
    let oldest = ready.values().map(|r| r.2).min().filter(|_| ready.len() == saved.len()).unwrap_or(floor);
    let (mut from, mut to) = (oldest.max(recent), end);
    let mut got: Option<History> = None;
    let mut asked = 0;
    loop {
        let answer = fetch(from, to, got.is_none(), to > recent).map_err(Stop::Net);
        if matches!(answer, Ok(None)) {
            break;
        }
        let read = answer.and_then(|payload| {
            let payload = payload.unwrap_or_default();
            let page = sources::simplefin(&payload, item, &today.iso())
                .map_err(|problem| Stop::Bank(sources::simplefin_reported(&payload, &[], &[]).0.unwrap_or_else(|| sources::simplefin_problem(&problem))))?;
            let list = |key| page.at(key).as_array().map_or(&[][..], Vec::as_slice);
            let reported = sources::simplefin_reported(&payload, list("accounts"), list("unread"));
            Ok((page, reported))
        });
        let (page, (said, general, named)) = match (read, &mut got) {
            (Ok(read), _) => read,
            (Err(stop), None) => return Err(stop),
            (Err(stop), Some(history)) => {
                history.note.get_or_insert(format!("{} Newer days are saved.", match stop { Stop::Net(e) => e.to_string(), Stop::Bank(e) => e }));
                break;
            }
        };
        let list = |key| page.at(key).as_array().cloned().unwrap_or_default();
        asked += 1;
        let newest = got.is_none();
        if newest {
            let accounts = list("accounts");
            if let Some(said) = said.as_ref().filter(|_| accounts.is_empty()) {
                return Err(Stop::Bank(said.clone()));
            }
            got = Some(History { accounts, institution: page.at("institution").clone(), named: named.clone(), ..History::default() });
            for row in list("transactions") {
                // The first charge of an account whose bank had sent none: there may be older ones now.
                if saved.get(row.s("account_id")).is_some_and(|s| !s.charges) {
                    ready.remove(row.s("account_id"));
                }
            }
        }
        let history = got.as_mut().unwrap();
        if history.note.is_none() {
            history.note = said.map(|said| format!("{said} Everything else is saved."));
        }
        let current: BTreeSet<String> = history.accounts.iter().map(|a| a.s("account_id").to_owned()).collect();
        for row in list("transactions") {
            let id = row.s("transaction_id").to_owned();
            if current.contains(row.s("account_id"))
                && history.transactions.get(&id).is_none_or(|seen| seen.i("pending") != 0 && row.i("pending") == 0)
            {
                history.transactions.insert(id, row);
            }
        }
        let listed = list("accounts");
        for id in current {
            if history.stopped.contains(&id) {
                continue;
            }
            if general || named.contains(&id) || !listed.iter().any(|a| a.s("account_id") == id) {
                history.stopped.insert(id);
                continue;
            }
            history.covered.push((id.clone(), from.iso(), (!newest).then(|| to.iso())));
            let reach = history.reach.get(&id).map_or(from, |day| from.min(*day));
            history.reach.insert(id, reach);
        }
        // The day before which each account still misses some.
        let more: Vec<_> = history.reach.iter().filter(|(id, _)| !history.stopped.contains(*id)).map(|(id, day)| {
            (id, ready.get(id.as_str()).filter(|r| *day <= r.2).map_or(*day, |r| r.0.min(*day)))
        }).filter(|(_, day)| *day > floor).collect();
        let limit = if more.iter().all(|(id, _)| ready.contains_key(id.as_str())) { LATER_REQUESTS } else { FIRST_REQUESTS };
        let Some(next) = more.iter().map(|(_, day)| *day).max().filter(|_| asked < limit) else { break };
        to = next;
        from = add(to, -WINDOW_DAYS)?.max(floor);
    }
    let mut got = got.unwrap();
    for (id, day) in &mut got.reach {
        if let Some((first, ..)) = ready.get(id.as_str()).filter(|r| *day <= r.1) {
            *day = (*day).min(*first);
        }
    }
    Ok(got)
}

/// The last day the bank data is known to reach. A clock that is ahead says today too early, so believe the
/// newest balance date, unless it is so old that the bank must have stopped sending one.
fn heard(accounts: &[Value], today: Day) -> Day {
    let newest = accounts.iter().filter_map(|a| Day::parse_iso(a.s("balance_date")).ok()).max().unwrap_or(today);
    if (0..=HOLD_DAYS).contains(&(today.ordinal() - newest.ordinal())) { newest } else { today }
}

/// None unless both are the same amount at the same shop on one account; 1 when the names match in full.
fn same_kind(hold: &Value, t: &Value) -> Option<i8> {
    if hold.s("account_id") != t.s("account_id") || hold.i("amount_cents") != t.i("amount_cents") {
        return None;
    }
    let keys = [hold, t].map(|row| rebuild::engine::merchant_key(row.at("name").as_str(), None));
    let words = |key: &str| key.split_whitespace().filter(|w| w.bytes().all(|c| c.is_ascii_alphabetic()) && !["pending", "hold", "auth", "authorization"].contains(w))
        .map(str::to_owned).collect::<BTreeSet<_>>();
    let (one, two) = (words(&keys[0]), words(&keys[1]));
    if !one.is_empty() && !two.is_empty() && one.is_disjoint(&two) {
        return None;
    }
    Some(i8::from(!one.is_empty() && keys[0] == keys[1]))
}

/// How well a posted charge fits a hold that is gone, by name and by day, or None when it can't be the same.
/// The day is -1 when the charge names a day of purchase that is not the hold's.
fn alike(hold: &Value, t: &Value) -> Option<(i8, i8)> {
    let name = same_kind(hold, t)?;
    let start = Day::parse_iso(hold.s("date")).ok()?.ordinal();
    let days = Day::parse_iso(t.s("date")).ok()?.ordinal() - start;
    // Some banks repeat the posting day as the day of purchase; that says nothing.
    let odd = !["", t.s("date")].contains(&t.s("bought")) && (Day::parse_iso(t.s("bought")).ok()?.ordinal() - start).abs() > 1;
    let near = match days {
        -3..=FOLLOW_DAYS if odd => -1,
        -3..=FOLLOW_DAYS if t.s("bought") == hold.s("date") => 3,
        0..=5 => 2,
        -3..=14 => 1,
        15..=FOLLOW_DAYS => 0,
        _ => return None,
    };
    Some((name, near))
}

type Covered = [(String, String, Option<String>)];
fn dropped(hold: &Value, covered: &Covered) -> bool {
    let (account, date) = (hold.s("account_id"), hold.s("date"));
    covered.iter().any(|(id, from, to)| id == account && from.as_str() <= date && to.as_deref().is_none_or(|to| date < to))
}

/// The posted charge each hold became, when only one fits: what a person wrote on the hold belongs there.
/// A charge that fits two holds, or a hold that fits two charges, is left alone unless one fits better by name
/// and by day. These fit only when nothing else of that shop and amount is around: a charge that names another
/// day of purchase (an order charged when it ships), one the bank listed beside the hold, and one that comes
/// up to a week after the hold went. `went` has the holds that are gone since an earlier sync.
fn followed(
    holds: &[Value],
    went: &[Value],
    transactions: &BTreeMap<String, Value>,
    known: &Known,
    saved: &BTreeMap<String, Saved>,
    covered: &Covered,
    today: Day,
) -> BTreeMap<String, String> {
    let usual = |hold: &Value, charge: &str| known.iter().chain(transactions)
        .any(|(id, row)| id != charge && id != hold.s("transaction_id") && same_kind(hold, row).is_some());
    let held = |id: &str| holds.iter().any(|h| h.s("transaction_id") == id);
    let mut fits = vec![];
    for hold in holds.iter().chain(went).filter(|h| !transactions.contains_key(h.s("transaction_id"))) {
        let id = hold.s("transaction_id");
        let late = !held(id);
        let gone = late || dropped(hold, covered);
        let (first, last) = saved.get(hold.s("account_id")).map_or((None, None), |s| (s.from, s.to));
        for (charge, t) in transactions.iter().filter(|(_, t)| t.i("pending") == 0) {
            if held(charge) {
                continue;
            }
            if late && Day::parse_iso(t.s("date")).ok().zip(Day::parse_iso(hold.s("went")).ok()).is_none_or(|(day, went)| day.ordinal() - went.ordinal() > LATE_DAYS) {
                continue;
            }
            let mut only = late;
            if let Some(old) = known.get(charge) {
                let stamp = old.s("updated_at");
                // It was there while the hold was: another purchase.
                if !old.at("pending_transaction_id").is_null() || late || !gone || stamp <= hold.s("updated_at") {
                    continue;
                }
                only = !(first.is_none_or(|first| hold.s("date") < first.iso().as_str())
                    || stamp.get(..10).zip(last.map(Day::iso)).is_some_and(|(day, last)| hold.s("date") <= last.as_str()
                        && last.as_str() <= t.s("date") && last.as_str() < day && day <= today.iso().as_str()));
            }
            if let Some(rank) = alike(hold, t).filter(|rank| (gone || rank.1 > 0) && (rank.1 >= 0 && !only || !usual(hold, charge))) {
                fits.push((id, charge, rank));
            }
        }
    }
    fits.iter().filter(|(hold, charge, rank)| fits.iter().all(|(h, c, other)| {
        (h == hold) == (c == charge) || other != rank && other.0 <= rank.0 && other.1 <= rank.1
    })).map(|(hold, charge, _)| ((*charge).clone(), (*hold).to_owned())).collect()
}

/// Stored holds to drop: the bank no longer lists them, or the same amount has since posted.
fn gone_holds(
    holds: &[Value],
    transactions: &BTreeMap<String, Value>,
    known: &Known,
    covered: &Covered,
    became: &BTreeMap<String, String>,
) -> Vec<String> {
    let mut posted: Vec<_> = transactions.iter().filter(|(id, t)| t.i("pending") == 0 && !known.contains_key(*id) && !became.contains_key(*id)).map(|(_, t)| t).collect();
    let day = |row: &Value| Day::parse_iso(row.s("date")).map_or(0, |d| d.ordinal());
    let mut gone = vec![];
    for hold in holds.iter().filter(|h| !transactions.contains_key(h.s("transaction_id"))) {
        let id = hold.s("transaction_id");
        if !became.values().any(|h| h == id) && !dropped(hold, covered) {
            // An account with an error may leave a hold out by mistake, so look for the charge it became.
            let Some(at) = posted.iter().position(|t| t.s("account_id") == hold.s("account_id") && t.i("amount_cents") == hold.i("amount_cents")
                && (0..=14).contains(&(day(t) - day(hold)))) else { continue };
            posted.remove(at);
        }
        gone.push(id.to_owned());
    }
    gone
}

#[cfg(test)]
mod tests {
    use super::*;

    fn today() -> Day {
        Day::parse_iso("2030-06-15").unwrap()
    }
    fn ago(days: i64) -> Day {
        today().add_days(-days).unwrap()
    }
    fn seconds(day: Day) -> i64 {
        (day.ordinal() as i64 - 719163) * 86400
    }
    fn charge(id: &str, days: i64, pending: bool) -> Value {
        json!({"id":id,"amount":"-8.00","description":id,"pending":pending,"transacted_at":seconds(ago(days)),
            "posted":if pending { 0 } else { seconds(ago(days)) }})
    }
    fn saved(rows: &[(&str, i64, i64, Option<i64>)]) -> BTreeMap<String, Saved> {
        rows.iter().map(|(id, from, to, hold)| ((*id).to_owned(), Saved { from: Some(ago(*from)), to: Some(ago(*to)), hold: hold.map(ago), charges: true })).collect()
    }

    /// Reads from a bridge that keeps the published rules. An account with no rows sends no list.
    fn read(saved: &BTreeMap<String, Saved>, bank: &[(&str, Option<Vec<Value>>)], errors: Value) -> (History, Vec<(Day, Day)>) {
        let mut asked = vec![];
        let got = read_history(saved, today(), "item", |from, to, _, recent| {
            assert!((1..=44).contains(&(to.ordinal() - from.ordinal())), "SimpleFIN recommends 45 days at most");
            assert_eq!(recent, to > ago(43));
            asked.push((from, to));
            let accounts: Vec<_> = bank.iter().map(|(id, charges)| {
                let mut account = json!({"id":id,"name":id,"conn_id":id,"currency":"USD","balance":"10","balance-date":seconds(today())});
                if let Some(charges) = charges {
                    account["transactions"] = charges.iter().filter(|t| (seconds(from)..seconds(to)).contains(&t.i("transacted_at"))).cloned().collect();
                }
                account
            }).collect();
            Ok(Some(json!({"errlist":errors,"accounts":accounts})))
        });
        (got.ok().unwrap(), asked)
    }
    fn ids(got: &History) -> Vec<&str> {
        got.transactions.keys().map(String::as_str).collect()
    }

    #[test]
    fn a_first_sync_reads_two_years_and_today_in_steps_the_bank_allows() {
        let (got, asked) = read(&BTreeMap::new(), &[("a", Some(vec![charge("new", 0, false), charge("spring", 200, false), charge("old", 729, false)]))], json!([]));
        assert_eq!(ids(&got), ["a:new", "a:spring"]);
        assert_eq!((asked.len(), asked[0], asked[8].0), (9, (ago(43), ago(-1)), ago(395)));
        assert!(asked.windows(2).all(|pair| pair[0].0 == pair[1].1), "no day is left out");
        // The next sync carries on where this one stopped.
        let (_, asked) = read(&saved(&[("a", 395, 0, None)]), &[("a", Some(vec![]))], json!([]));
        assert_eq!((asked.len(), asked[0], asked[1]), (5, (ago(7), ago(-1)), (ago(439), ago(395))));
        let (_, asked) = read(&saved(&[("a", 730, 0, None)]), &[("a", Some(vec![]))], json!([]));
        assert_eq!(asked, [(ago(7), ago(-1))]);
        // A hold of 70 days takes a second request, and the history read before is not read again.
        let (got, asked) = read(&saved(&[("a", 730, 0, Some(70))]), &[("a", Some(vec![]))], json!([]));
        assert_eq!((asked, got.reach["a"]), (vec![(ago(43), ago(-1)), (ago(87), ago(43))], ago(730)));
    }

    #[test]
    fn an_error_at_one_bank_touches_only_that_bank() {
        let bank = [("a", Some(vec![charge("coffee", 0, false)])), ("b", Some(vec![]))];
        let (got, asked) = read(&saved(&[("a", 730, 1, None), ("b", 730, 1, Some(2))]), &bank, json!([{"code":"con.auth","conn_id":"b","msg":"Sign in"}]));
        assert_eq!((ids(&got), asked.len()), (vec!["a:coffee"], 1));
        assert_eq!(got.note.as_deref(), Some("SimpleFIN: Sign in. Sign in to the bank on SimpleFIN's site, then sync again. Everything else is saved."));
        assert_eq!(got.reach.keys().collect::<Vec<_>>(), ["a"], "the other bank is asked for the same days again");
        assert!(got.covered.iter().all(|(id, ..)| id == "a"));
    }

    #[test]
    fn a_hold_older_than_a_week_goes_once_it_posts() {
        let hold = json!({"transaction_id":"a:hold","account_id":"a","date":ago(30).iso(),"amount_cents":800});
        let (got, _) = read(&saved(&[("a", 730, 1, Some(30))]), &[("a", Some(vec![charge("posted", 0, false)]))], json!([]));
        assert_eq!(gone_holds(&[hold.clone()], &got.transactions, &Known::new(), &got.covered, &BTreeMap::new()), ["a:hold"]);
        // Still listed, or left out while the bank reports an error: it stays.
        let (got, _) = read(&saved(&[("a", 730, 1, Some(30))]), &[("a", Some(vec![charge("hold", 30, true)]))], json!([]));
        assert!(gone_holds(&[hold.clone()], &got.transactions, &Known::new(), &got.covered, &BTreeMap::new()).is_empty());
        let (got, _) = read(&saved(&[("a", 730, 1, Some(30))]), &[("a", Some(vec![]))], json!([{"account_id":"a","msg":"x"}]));
        assert!(gone_holds(&[hold], &got.transactions, &Known::new(), &got.covered, &BTreeMap::new()).is_empty());
    }

    #[test]
    fn a_list_left_out_is_an_empty_one() {
        let (got, asked) = read(&BTreeMap::new(), &[("quiet", None)], json!([]));
        assert_eq!((asked.len(), &got.reach), (9, &BTreeMap::from([("quiet".to_owned(), ago(395))])));
        // Until its first charge comes: then the older ones may be there too.
        let mut stored = saved(&[("quiet", 730, 0, None)]);
        stored.get_mut("quiet").unwrap().charges = false;
        assert_eq!(read(&stored, &[("quiet", None)], json!([])).1.len(), 1);
        assert_eq!(read(&stored, &[("quiet", Some(vec![charge("first", 1, false)]))], json!([])).1.len(), 9);
    }

    #[test]
    fn a_clock_that_is_ahead_does_not_move_the_last_day_read() {
        let said = |days: i64| [json!({"balance_date":ago(days).iso()}), json!({"balance_date":""}), json!({"balance_date":ago(300).iso()})];
        for (days, last) in [(0, 0), (5, 5), (80, 80), (81, 0), (-2, 0)] {
            assert_eq!(heard(&said(days), today()), ago(last), "{days}");
        }
    }

    #[test]
    fn a_clock_that_was_ahead_reads_everything_again() {
        let (got, asked) = read(&saved(&[("a", 730, -9000, None)]), &[("a", Some(vec![charge("coffee", 0, false)]))], json!([]));
        assert_eq!((ids(&got), asked[0].1), (vec!["a:coffee"], ago(-1)));
        assert_eq!(asked.last().unwrap().0, ago(395));
    }
}
