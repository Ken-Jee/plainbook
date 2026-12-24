mod catbars;
mod checks;
pub mod db;
pub mod dt;
pub mod engine;
pub mod folders;
mod home;
mod insights;
pub mod json;
mod pages;
pub use pages::suggest_budgets;
mod periods;
pub use periods::spent_between;
pub mod py;
mod recurring;
mod same;
pub mod search;
pub mod status;
pub mod tax;
pub mod trials;
pub mod unicode;
pub mod valuation;

use hub_data::HubData;
use money_core::Day;
use rusqlite::Connection;
use serde_json::{Map, Value, json};
use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::AtomicBool;

#[derive(Debug, Clone, Default)]
pub struct Config {
    pub data_dir: PathBuf,
    pub stale_hours: f64,
    pub link_helper: bool,
    pub receipts: bool,
}

pub struct View {
    pub d: Value,
    pub tax: tax::Taxonomy,
    pub as_of: Day,
    pub recurring_annotated: AtomicBool,
    /// Accounts not in US dollars and their rows, for the assistant: found at its first question, kept as long as the rest.
    pub outside: std::sync::OnceLock<(std::collections::BTreeSet<String>, Vec<Value>)>,
    memo: std::sync::Mutex<std::collections::HashMap<String, Value>>,
    lists: std::sync::Mutex<std::collections::VecDeque<(String, Value)>>,
}

/// The most transaction rows kept ready to send again. Every search and every "Show more" is a new list.
const LIST_ROWS: usize = 2000;

impl View {
    pub fn new(data: &HubData, hub: &Connection) -> Result<View, String> {
        View::from_value(serde_json::to_value(data).map_err(|e| e.to_string())?, hub)
    }

    pub fn from_json(raw: &[u8], hub: &Connection) -> Result<View, String> {
        View::from_value(serde_json::from_slice(raw).map_err(|e| e.to_string())?, hub)
    }

    pub fn from_value(d: Value, hub: &Connection) -> Result<View, String> {
        let as_of = Day::parse_iso(d["as_of"].as_str().unwrap_or("")).map_err(|e| e.to_string())?;
        let tax = tax::Taxonomy::load(hub).map_err(|e| e.to_string())?;
        Ok(View { d, tax, as_of, recurring_annotated: AtomicBool::new(false), outside: Default::default(), memo: Default::default(), lists: Default::default(),
        })
    }
}

impl View {
    pub fn memo<E>(&self, key: &str, f: impl FnOnce() -> Result<Value, E>) -> Result<Value, E> {
        if let Some(v) = self.memo.lock().unwrap_or_else(std::sync::PoisonError::into_inner).get(key) {
            return Ok(v.clone());
        }
        let v = f()?;
        let mut m = self.memo.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        if m.len() < 512 {
            m.insert(key.to_string(), v.clone());
        }
        Ok(v)
    }

    /// `memo` for a page of `items`: keeps the newest lists, up to `LIST_ROWS` rows.
    pub fn memo_list<E>(&self, key: &str, f: impl FnOnce() -> Result<Value, E>) -> Result<Value, E> {
        let lock = || self.lists.lock().unwrap_or_else(std::sync::PoisonError::into_inner);
        if let Some((_, v)) = lock().iter().find(|(k, _)| k == key) {
            return Ok(v.clone());
        }
        let v = f()?;
        let size = |v: &Value| v["items"].as_array().map_or(0, Vec::len);
        let mut lists = lock();
        lists.push_back((key.to_string(), v.clone()));
        let mut rows: usize = lists.iter().map(|(_, v)| size(v)).sum();
        while rows > LIST_ROWS || lists.len() > 512 {
            rows -= lists.pop_front().map_or(0, |(_, v)| size(&v));
        }
        Ok(v)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn long_browsing_keeps_only_the_newest_lists() {
        let v = View { d: Value::Null, tax: tax::Taxonomy::new(vec![]), as_of: Day::parse_iso("2030-06-15").unwrap(),
            recurring_annotated: AtomicBool::new(false), outside: Default::default(), memo: Default::default(), lists: Default::default() };
        let page = |n: usize| json!({"items": vec![n; 100], "offset": n});
        for n in 0..167 {
            assert_eq!(v.memo_list(&format!("offset={n}"), || Ok::<_, ()>(page(n))), Ok(page(n)));
        }
        let kept: usize = v.lists.lock().unwrap().iter().map(|(_, v)| v["items"].as_array().unwrap().len()).sum();
        assert_eq!(kept, LIST_ROWS);
        assert_eq!(v.memo_list("offset=166", || Err("made again")), Ok(page(166)));
        assert_eq!(v.memo_list("offset=0", || Err("made again")), Err("made again"));
        for n in 0..2000 {
            v.memo_list(&format!("q={n}"), || Ok::<_, ()>(json!({"items": []}))).unwrap();
        }
        assert!(v.lists.lock().unwrap().len() <= 512);
    }

    #[test]
    fn a_full_disk_is_said_plainly() {
        let db = rusqlite::Connection::open_in_memory().unwrap();
        db.execute_batch("PRAGMA max_page_count=2; CREATE TABLE t(x)").unwrap();
        let refused = db.execute("INSERT INTO t VALUES(zeroblob(100000))", []).unwrap_err();
        assert!(matches!(Fail::from(refused), Fail::Api(507, message, _) if message == DISK_FULL));
        let other = db.execute("INSERT INTO missing VALUES(1)", []).unwrap_err();
        assert!(matches!(Fail::from(other), Fail::Crash("OperationalError")));
    }
}

pub trait Source {
    fn view(&self) -> Result<Arc<View>, Fail>;
}

pub struct Ctx<'a> {
    pub src: &'a dyn Source,
    pub hub: &'a Connection,
    pub money: &'a Connection,
    pub today: Day,
    pub cfg: &'a Config,
}

impl Ctx<'_> {
    pub fn view(&self) -> Result<Arc<View>, Fail> {
        self.src.view()
    }
}

pub struct Reply {
    pub status: u16,
    pub content_type: &'static str,
    pub body: Vec<u8>,
}

pub const JSON: &str = "application/json; charset=utf-8";

#[derive(Debug)]
pub enum Fail {
    Api(u16, String, Option<Map<String, Value>>),
    Crash(&'static str),
    Unavailable(String),
}

pub const DISK_FULL: &str = "The disk is full. Free some space, then try again.";

impl From<rusqlite::Error> for Fail {
    fn from(e: rusqlite::Error) -> Fail {
        if e.sqlite_error_code() == Some(rusqlite::ErrorCode::DiskFull) {
            return err(507, DISK_FULL);
        }
        Fail::Crash("OperationalError")
    }
}

pub type Res = Result<Value, Fail>;

pub fn err(status: u16, msg: impl Into<String>) -> Fail {
    Fail::Api(status, msg.into(), None)
}

pub struct Q<'a>(Vec<(&'a str, &'a str)>);

impl<'a> Q<'a> {
    pub fn new(query: &'a [(String, String)]) -> Q<'a> {
        Q(query.iter().filter(|(_, v)| !v.is_empty()).map(|(k, v)| (k.as_str(), v.as_str())).collect())
    }

    pub fn key(&self) -> String {
        self.0.iter().map(|(k, v)| format!("{k}={v}")).collect::<Vec<_>>().join("&")
    }

    pub fn get(&self, k: &str) -> Option<&'a str> {
        self.0.iter().rev().find(|(x, _)| *x == k).map(|(_, v)| *v)
    }

    pub fn int(&self, k: &str, default: i64) -> Result<i64, Fail> {
        match self.get(k) {
            None => Ok(default),
            Some(v) => unicode::int(v).ok_or_else(|| err(400, format!("{k} must be a number"))),
        }
    }
}

pub fn month_arg(v: Option<&str>, default: &str) -> Result<String, Fail> {
    let v = v.unwrap_or(default);
    let c: Vec<char> = v.chars().collect();
    let ok = c.len() == 7
        && c.iter().enumerate().all(|(i, ch)| {
            if i == 4 { *ch == '-' } else { unicode::digit(*ch).is_some()
            }
        });
    if ok { Ok(v.to_string()) } else { Err(err(400, "bad month")) }
}

fn reply(r: Res) -> Option<Reply> {
    let (status, v) = match r {
        Ok(v) => (200, v),
        Err(Fail::Api(status, msg, extra)) => {
            let mut m = Map::new();
            m.insert("error".into(), Value::String(msg));
            m.extend(extra.unwrap_or_default());
            (status, Value::Object(m))
        }
        Err(Fail::Crash(name)) => (500, json!({"error": format!("server error ({name})")})),
        Err(Fail::Unavailable(_)) => return None,
    };
    Some(Reply { status, content_type: JSON, body: json::dumps(&v),
    })
}

fn tail<'p>(path: &'p str, prefix: &str) -> Option<&'p str> {
    path.strip_prefix(prefix).filter(|s| !s.is_empty())
}

fn segment<'p>(path: &'p str, prefix: &str) -> Option<&'p str> {
    tail(path, prefix).filter(|s| !s.contains('/'))
}

pub use trials::fmt_day;
pub use recurring::{pay_suggestions, pick_paychecks};

pub fn unusual(v: &View, since: &str) -> Vec<Value> {
    home::unusual_charges(v, since)
}

pub fn get(ctx: &Ctx, path: &str, query: &[(String, String)]) -> Option<Reply> {
    std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| answer(ctx, path, query)))
        .unwrap_or_else(|_| reply(Err(Fail::Crash("PanicException"))))
}

fn answer(ctx: &Ctx, path: &str, query: &[(String, String)]) -> Option<Reply> {
    if path == "/api/receipts" || path.starts_with("/api/receipts/") {
        return None;
    }
    let q = Q::new(query);
    if path == "/api/transactions.csv" {
        return match pages::transactions_csv(ctx, &q) {
            Ok(Value::String(csv)) => Some(Reply { status: 200, content_type: "text/csv; charset=utf-8", body: csv.into_bytes(),
            }),
            other => reply(other),
        };
    }
    reply(route(ctx, path, &q))
}

#[derive(Clone, Copy, Debug)]
pub enum Route<'a> {
    Meta,
    Logos,
    Connections,
    Home,
    Transactions,
    TransactionTags,
    Spend,
    CategoryBars,
    Periods,
    Folders,
    CategoryHints,
    Taxonomy,
    Rules,
    Plan,
    Subscriptions,
    Trials,
    Entries,
    Recurring,
    Planner,
    PayPicks,
    Checks,
    Feedback,
    Sync,
    Reconcile,
    Accounts,
    Goals,
    Push,
    Insights,
    Csv,
    Transaction(&'a str),
    Merchant(&'a str),
    Category(&'a str),
    Folder(&'a str),
    Account(&'a str),
}

pub fn select(path: &str) -> Option<Route<'_>> {
    match path {
        "/api/meta" => return Some(Route::Meta),
        "/api/logos" => return Some(Route::Logos),
        "/api/connections" => return Some(Route::Connections),
        "/api/home" => return Some(Route::Home),
        "/api/transactions" => return Some(Route::Transactions),
        "/api/transaction-tags" => return Some(Route::TransactionTags),
        "/api/spend" => return Some(Route::Spend),
        "/api/category-bars" => return Some(Route::CategoryBars),
        "/api/periods" => return Some(Route::Periods),
        "/api/folders" => return Some(Route::Folders),
        "/api/category-hints" => return Some(Route::CategoryHints),
        "/api/taxonomy" => return Some(Route::Taxonomy),
        "/api/rules" => return Some(Route::Rules),
        "/api/plan" => return Some(Route::Plan),
        "/api/subscriptions" => return Some(Route::Subscriptions),
        "/api/trials" => return Some(Route::Trials),
        "/api/entries" => return Some(Route::Entries),
        "/api/recurring" => return Some(Route::Recurring),
        "/api/planner" => return Some(Route::Planner),
        "/api/pay-picks" => return Some(Route::PayPicks),
        "/api/checks" => return Some(Route::Checks),
        "/api/feedback" => return Some(Route::Feedback),
        "/api/sync" => return Some(Route::Sync),
        "/api/reconcile" => return Some(Route::Reconcile),
        "/api/accounts" => return Some(Route::Accounts),
        "/api/goals" => return Some(Route::Goals),
        "/api/push" => return Some(Route::Push),
        "/api/insights" => return Some(Route::Insights),
        "/api/transactions.csv" => return Some(Route::Csv),
        _ => {}
    }
    if let Some(id) = segment(path, "/api/transactions/") {
        return Some(Route::Transaction(id));
    }
    if let Some(key) = tail(path, "/api/merchant/").filter(|k| !k.contains('\n')) {
        return Some(Route::Merchant(key));
    }
    if let Some(id) = segment(path, "/api/category/") {
        return Some(Route::Category(id));
    }
    if let Some(slug) = segment(path, "/api/folders/") {
        return Some(Route::Folder(slug));
    }
    if let Some(id) = segment(path, "/api/accounts/") {
        return Some(Route::Account(id));
    }
    None
}

fn route(ctx: &Ctx, path: &str, q: &Q) -> Res {
    match select(path) {
        Some(Route::Meta) => status::meta(ctx),
        Some(Route::Logos) => status::logos(ctx),
        Some(Route::Connections) => status::connections(ctx),
        Some(Route::Home) => home::home(ctx, q),
        Some(Route::Transactions) => pages::transactions(ctx, q),
        Some(Route::TransactionTags) => pages::transaction_tags(ctx),
        Some(Route::Spend) => pages::spend(ctx, q),
        Some(Route::CategoryBars) => catbars::category_bars(ctx, q),
        Some(Route::Periods) => periods::periods(ctx, q),
        Some(Route::Folders) => folders::folders_list(ctx, q),
        Some(Route::CategoryHints) => pages::category_hints(ctx),
        Some(Route::Taxonomy) => pages::taxonomy(ctx),
        Some(Route::Rules) => status::rules(ctx),
        Some(Route::Plan) => pages::plan(ctx, q.get("month")),
        Some(Route::Subscriptions) => recurring::subscriptions(ctx),
        Some(Route::Trials) => trials::trials(ctx),
        Some(Route::Entries) => recurring::entries(ctx),
        Some(Route::Recurring) => recurring::recurring(ctx),
        Some(Route::Planner) => recurring::planner(ctx),
        Some(Route::PayPicks) => recurring::pay_picks(ctx, q),
        Some(Route::Checks) => checks::checks(ctx),
        Some(Route::Feedback) => status::feedback(ctx, q),
        Some(Route::Sync) => status::sync(ctx),
        Some(Route::Reconcile) => status::reconcile(ctx),
        Some(Route::Accounts) => pages::accounts(ctx),
        Some(Route::Goals) => pages::goals(ctx),
        Some(Route::Push) => status::push(ctx),
        Some(Route::Insights) => insights::insights_route(ctx),
        Some(Route::Csv) => pages::transactions_csv(ctx, q),
        Some(Route::Transaction(id)) => pages::transaction(ctx, id),
        Some(Route::Merchant(key)) => pages::merchant(ctx, key, q),
        Some(Route::Category(id)) => pages::category(ctx, id, q),
        Some(Route::Folder(slug)) => folders::folder_page(ctx, slug, q),
        Some(Route::Account(id)) => pages::account(ctx, id),
        None => Err(err(404, "not found")),
    }
}
