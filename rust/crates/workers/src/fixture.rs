
use crate::pyrandom::Random;
use crate::usage;
use money_core::{Cents, CentsOverflow, Day, DayError};
use rusqlite::{Connection, OpenFlags, params};
use std::collections::HashMap;
use std::fmt;
use std::path::Path;

const SCHEMA: &str = "
CREATE TABLE items(
  item_id TEXT PRIMARY KEY, env TEXT NOT NULL, token_item TEXT NOT NULL,
  institution_id TEXT, institution_name TEXT, cursor TEXT,
  last_sync_at TEXT, last_sync_ok INTEGER, last_error_code TEXT,
  item_error_code TEXT, bank_last_success TEXT, bank_last_failure TEXT);
CREATE TABLE accounts(
  account_id TEXT PRIMARY KEY, item_id TEXT NOT NULL, name TEXT, official_name TEXT,
  type TEXT, subtype TEXT, updated_at TEXT NOT NULL);
CREATE TABLE balances(
  account_id TEXT NOT NULL, fetched_at TEXT NOT NULL, current_cents INTEGER,
  available_cents INTEGER, limit_cents INTEGER, currency TEXT,
  PRIMARY KEY(account_id, fetched_at));
CREATE TABLE transactions(
  transaction_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, item_id TEXT NOT NULL,
  date TEXT NOT NULL, authorized_date TEXT, amount_cents INTEGER NOT NULL, currency TEXT,
  name TEXT, merchant_name TEXT, pending INTEGER NOT NULL, pending_transaction_id TEXT,
  category_primary TEXT, category_detailed TEXT, payment_channel TEXT,
  updated_at TEXT NOT NULL);
CREATE INDEX transactions_account_date ON transactions(account_id, date);
CREATE TABLE sync_runs(
  id INTEGER PRIMARY KEY, item_id TEXT, started_at TEXT, finished_at TEXT, ok INTEGER,
  added INTEGER, modified INTEGER, removed INTEGER, error_code TEXT);
";

const ITEM: &str = "item_synthetic_01";
const CHK: &str = "acc_chk_synthetic";
const SAV: &str = "acc_sav_synthetic";
const CARD: &str = "acc_card_synthetic";
const MONTHS: i64 = 24;

#[derive(Debug)]
pub enum Error {
    Refused(String),
    Date(DayError),
    Sql(rusqlite::Error),
    Io(std::io::Error),
    Money,
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Refused(m) => f.write_str(m),
            Error::Date(DayError::Overflow) => f.write_str("OverflowError: date value out of range"),
            Error::Date(e) => write!(f, "ValueError: {e}"),
            Error::Sql(e) => write!(f, "sqlite3.OperationalError: {e}"),
            Error::Io(e) => write!(f, "OSError: {e}"),
            Error::Money => f.write_str("OverflowError: cents out of range"),
        }
    }
}

impl From<DayError> for Error {
    fn from(e: DayError) -> Self {
        Error::Date(e)
    }
}
impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        Error::Sql(e)
    }
}
impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Error::Io(e)
    }
}
impl From<CentsOverflow> for Error {
    fn from(_: CentsOverflow) -> Self {
        Error::Money
    }
}

pub struct Counts {
    pub transactions: usize,
    pub accounts: usize,
    pub payday_anchor: Day,
}

impl fmt::Display for Counts {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{{'transactions': {}, 'accounts': {}, 'payday_anchor': '{}'}}", self.transactions, self.accounts, self.payday_anchor)
    }
}

struct Txn {
    acc: &'static str,
    day: Day,
    authorized: Day,
    amount: Cents,
    name: &'static str,
    merchant: Option<&'static str>,
    pending: i64,
    cat: &'static str,
    detail: &'static str,
    channel: &'static str,
}

struct Book {
    start: Day,
    as_of: Day,
    txns: Vec<Txn>,
}

fn round2(x: f64) -> f64 {
    format!("{x:.2}").parse().unwrap_or(x)
}

fn py_cents(dollars: f64) -> Cents {
    Cents((dollars * 100.0).round_ties_even() as i64)
}

impl Book {
    #[allow(clippy::too_many_arguments)]
    fn add(&mut self, acc: &'static str, d: Day, dollars: f64, name: &'static str, merchant: Option<&'static str>,
           cat: &'static str, detail: &'static str, channel: &'static str, pending: i64) -> Result<(), Error> {
        if d < self.start || d > self.as_of {
            return Ok(());
        }
        let authorized = d.add_days(-1)?;
        self.txns.push(Txn { acc, day: d, authorized, amount: py_cents(dollars), name, merchant, pending, cat, detail, channel });
        Ok(())
    }

    #[allow(clippy::too_many_arguments)]
    fn shop(&mut self, acc: &'static str, d: Day, dollars: f64, name: &'static str, merchant: Option<&'static str>,
            cat: &'static str, detail: &'static str, channel: &'static str) -> Result<(), Error> {
        self.add(acc, d, dollars, name, merchant, cat, detail, channel, 0)
    }
}

fn refuse_unless_fixture(path: &str) -> Result<(), Error> {
    let found = (|| -> rusqlite::Result<bool> {
        let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_CREATE | OpenFlags::SQLITE_OPEN_URI;
        let conn = Connection::open_with_flags(format!("file:{path}?mode=ro"), flags)?;
        let mut st = conn.prepare("SELECT 1 FROM items WHERE item_id=?")?;
        st.exists([ITEM])
    })();
    if found.unwrap_or(false) { Ok(()) } else { Err(Error::Refused(format!("refusing to replace {path}: not a synthetic fixture"))) }
}

fn pathlib_str(raw: &str) -> String {
    let root = if raw.starts_with("//") && !raw.starts_with("///") { "//" } else if raw.starts_with('/') { "/" } else { "" };
    let parts: Vec<&str> = raw.split('/').filter(|p| !p.is_empty() && *p != ".").collect();
    let s = format!("{root}{}", parts.join("/"));
    if s.is_empty() { ".".into() } else { s }
}

fn stamp_of(d: Day) -> String {
    format!("{}T06:31:00+00:00", d.iso())
}

type Bill = (u32, f64, &'static str, Option<&'static str>, &'static str, &'static str);

fn bills(power: f64, trash: f64, water: f64) -> [Bill; 17] {
    [
        (1, 1550.00, "RIVERBEND APTS ACH PMT", Some("Riverbend Apartments"), "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_RENT"),
        (15, 289.00, "DRIVEWELL AUTO FINANCE", Some("Drivewell Auto Finance"), "LOAN_PAYMENTS", "LOAN_PAYMENTS_CAR_PAYMENT"),
        (12, power, "SUNSHINE POWER CO BILLPAY", Some("Sunshine Power"), "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY"),
        (18, 85.00, "CELLWAVE WIRELESS AUTOPAY", Some("Cellwave Wireless"), "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_TELEPHONE"),
        (5, 69.99, "FIBERLINE INTERNET", Some("Fiberline"), "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_INTERNET_AND_CABLE"),
        (22, 142.30, "SHIELD AUTO INS PREM", Some("Shield Auto Insurance"), "GENERAL_SERVICES", "GENERAL_SERVICES_INSURANCE"),
        (9, 15.99, "STREAMFLIX.COM", Some("Streamflix"), "ENTERTAINMENT", "ENTERTAINMENT_TV_AND_MOVIES"),
        (14, 10.99, "TUNEBOX PREMIUM", Some("Tunebox"), "ENTERTAINMENT", "ENTERTAINMENT_MUSIC_AND_AUDIO"),
        (3, 2.99, "CLOUDLOCKER STORAGE", Some("CloudLocker"), "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES"),
        (1, 29.99, "FITLOOP MEMBERSHIP", Some("FitLoop"), "PERSONAL_CARE", "PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS"),
        (16, 8.99, "PRIMESHOW VIDEO", Some("PrimeShow"), "ENTERTAINMENT", "ENTERTAINMENT_TV_AND_MOVIES"),
        (25, 24.50, "PHARMAPLUS #221", Some("PharmaPlus"), "MEDICAL", "MEDICAL_PHARMACIES_AND_SUPPLEMENTS"),
        (2, 20.00, "NOTEWISE AI SUBSCRIPTION", Some("Notewise"), "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES"),
        (3, trash, "GREENBIN WASTE", None, "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_SEWAGE_AND_WASTE_MANAGEMENT"),
        (7, 2.99, "PAGEWISE BOOK CLUB", Some("Pagewise"), "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT"),
        (24, water, "CITY WATER UTILITY BILLPAY", None, "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_WATER"),
        (9, 6.00, "PEDALCO BIKE SHARE", None, "TRANSPORTATION", "TRANSPORTATION_BIKES_AND_SCOOTERS"),
    ]
}

type Shop = (&'static str, &'static str);
const GROC: [Shop; 2] = [("FRESHMART #0412", "FreshMart"), ("COSTBOX WHOLESALE #88", "Costbox")];
const DINE: [Shop; 5] = [("TACO ORBIT", "Taco Orbit"), ("BURGER BARN 3391", "Burger Barn"), ("CAFE LUNA", "Cafe Luna"),
    ("SUSHI GO EXPRESS", "Sushi Go"), ("DOORDISH*PIZZA PLANET", "Pizza Planet")];
const SHOPS: [Shop; 3] = [("MEGAMART ONLINE", "Megamart"), ("ZAPPY SHOES", "Zappy"), ("HOMEBASE DEPOT 0771", "Homebase Depot")];
const FUN: [Shop; 3] = [("CINEPLEX 14", "Cineplex"), ("STEAMY GAMES", "Steamy Games"), ("BOWL-O-RAMA", "Bowl-O-Rama")];
const COFFEE: [Shop; 2] = [("BEAN THERE COFFEE", "Bean There"), ("DRIPWORKS ESPRESSO", "Dripworks")];
const FAST: [Shop; 2] = [("BURGER BARN 3391", "Burger Barn"), ("TACO ORBIT", "Taco Orbit")];

pub fn build(raw_path: &str, as_of: Day, seed: &[u32]) -> Result<Counts, Error> {
    let mut rng = Random::from_words(seed);
    let path_s = pathlib_str(raw_path);
    let path = Path::new(&path_s);
    if path.exists() {
        refuse_unless_fixture(&path_s)?;
        std::fs::remove_file(path)?;
    }
    let conn = Connection::open(path)?;
    conn.execute_batch(SCHEMA)?;
    let stamp = stamp_of(as_of);
    let start = as_of.add_days(-30 * MONTHS)?;

    conn.execute_batch("BEGIN")?;
    conn.execute("INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", params![
        ITEM, "production", "plaid-access-token-synthetic", "ins_synthetic", "Example Credit Union", "cursor", stamp, 1,
        None::<&str>, None::<&str>, stamp, None::<&str>])?;
    for (acc, name, official, typ, sub) in [
        (CHK, "Basic Checking", "BASIC CHECKING", "depository", "checking"),
        (SAV, "Rainy Day Savings", "SAVINGS ACCOUNT", "depository", "savings"),
        (CARD, "Signature Visa", "VISA SIGNATURE", "credit", "credit card"),
    ] {
        conn.execute("INSERT INTO accounts VALUES(?,?,?,?,?,?,?)", params![acc, ITEM, name, official, typ, sub, stamp])?;
    }

    let mut b = Book { start, as_of, txns: Vec::new() };

    let friday = start.add_days((4 - start.weekday() as i64).rem_euclid(7))?;
    let mut paydays = Vec::new();
    let mut d = friday;
    while d <= as_of {
        paydays.push(d);
        d = d.add_days(14)?;
    }
    for &d in &paydays {
        let pay = -round2(1820.0 + rng.uniform(-40.0, 60.0));
        b.shop(CHK, d, pay, "ACME LOGISTICS PAYROLL DIR DEP", None, "INCOME", "INCOME_WAGES", "other")?;
    }

    let (y, m, _) = start.ymd();
    let mut cur = Day::from_ymd(y, m, 1)?;
    while cur <= as_of {
        let power = round2(rng.uniform(88.0, 165.0));
        let trash = round2(rng.uniform(10.4, 11.9));
        let water = round2(rng.uniform(140.0, 170.0));
        for (day, amt, name, merch, cat, det) in bills(power, trash, water) {
            let dd = cur.with_day(day)?.add_days(*rng.choice(&[0, 0, 0, 1]))?;
            b.shop(CHK, dd, amt, name, merch, cat, det, "online")?;
        }
        if cur >= as_of.add_days(-300)? {
            b.shop(CHK, cur.with_day(20)?, 7.99, "NEWSLY DIGITAL SUB", Some("Newsly"), "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT", "online")?;
        }
        let tdate = cur.with_day(2)?;
        b.shop(CHK, tdate, 100.00, "TRANSFER TO SAVINGS ACCOUNT", None, "TRANSFER_OUT", "TRANSFER_OUT_SAVINGS", "other")?;
        b.shop(SAV, tdate, -100.00, "TRANSFER FROM CHECKING", None, "TRANSFER_IN", "TRANSFER_IN_SAVINGS", "other")?;
        let pdate = cur.with_day(27)?;
        b.shop(CHK, pdate, 150.00, "VISA SIGNATURE PAYMENT", None, "LOAN_PAYMENTS", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT", "other")?;
        b.shop(CARD, pdate, -150.00, "PAYMENT - THANK YOU", None, "TRANSFER_IN", "TRANSFER_IN_ACCOUNT_TRANSFER", "other")?;
        let interest_day = cur.with_day(28)?;
        let interest = round2(rng.uniform(38.0, 46.0));
        b.shop(CARD, interest_day, interest, "PURCHASE INTEREST CHARGE", None, "BANK_FEES", "BANK_FEES_INTEREST_CHARGE", "other")?;
        if rng.random() < 0.35 {
            let fee_day = cur.with_day(rng.randint(10, 26) as u32)?;
            b.shop(CHK, fee_day, 20.00, "OVERDRAFT FEE", None, "BANK_FEES", "BANK_FEES_OVERDRAFT_FEES", "other")?;
        }
        cur = cur.with_day(28)?.add_days(4)?.with_day(1)?;
    }

    for &d in &paydays {
        if as_of.add_days(-420)? < d && d < as_of.add_days(-180)? {
            b.shop(CHK, d.add_days(-6)?, -150.00, "CASHBRIDGE ADVANCE", Some("CashBridge"), "LOAN_DISBURSEMENTS", "LOAN_DISBURSEMENTS_EWA", "online")?;
            b.shop(CHK, d, 150.00, "CASHBRIDGE ADVANCE REPAY", Some("CashBridge"), "LOAN_PAYMENTS", "LOAN_PAYMENTS_EWA", "online")?;
            b.shop(CHK, d, 4.99, "CASHBRIDGE EXPRESS FEE", Some("CashBridge"), "BANK_FEES", "BANK_FEES_OTHER_BANK_FEES", "online")?;
        }
    }
    let ago = |n: i64| as_of.add_days(-n);
    b.shop(CARD, ago(40)?, 189.99, "PARTSHIVE ELECTRONICS", Some("PartsHive"), "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS", "online")?;
    b.shop(CARD, ago(33)?, -45.00, "PARTSHIVE ELECTRONICS REFUND", Some("PartsHive"), "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS", "online")?;
    b.shop(CARD, ago(52)?, 3.12, "FOREIGN TRANSACTION FEE", None, "BANK_FEES", "BANK_FEES_FOREIGN_TRANSACTION_FEES", "other")?;
    b.shop(CHK, ago(20)?, 60.00, "ZELLE PAYMENT TO SAM Q", None, "TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER", "other")?;
    b.shop(CHK, ago(11)?, 850.00, "ZELLE PAYMENT TO SAM Q", None, "TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER", "other")?;

    let mut day = start;
    while day <= as_of {
        let wd = day.weekday();
        let pick = |rng: &mut Random, p: f64| if rng.random() < p { CARD } else { CHK };
        if wd < 5 && rng.random() < 0.3 {
            let &(nm, m) = rng.choice(&COFFEE);
            let acc = pick(&mut rng, 0.5);
            let amt = round2(rng.uniform(3.5, 7.8));
            b.shop(acc, day, amt, nm, Some(m), "FOOD_AND_DRINK", "FOOD_AND_DRINK_COFFEE", "in store")?;
        }
        if rng.random() < 0.18 {
            let &(nm, m) = rng.choice(&FAST);
            let amt = round2(rng.uniform(7.0, 19.0));
            b.shop(CHK, day, amt, nm, Some(m), "FOOD_AND_DRINK", "FOOD_AND_DRINK_FAST_FOOD", "in store")?;
        }
        if (wd == 5 || wd == 2) && rng.random() < 0.85 {
            let &(nm, m) = rng.choice(&GROC);
            let acc = pick(&mut rng, 0.3);
            let amt = round2(rng.uniform(42.0, 135.0));
            b.shop(acc, day, amt, nm, Some(m), "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES", "in store")?;
        }
        if rng.random() < 0.42 {
            let &(nm, m) = rng.choice(&DINE);
            let acc = pick(&mut rng, 0.4);
            let amt = round2(rng.uniform(8.0, 46.0));
            let channel = if nm.starts_with("DOORDISH") { "online" } else { "in store" };
            b.shop(acc, day, amt, nm, Some(m), "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT", channel)?;
        }
        if wd == 1 && rng.random() < 0.8 {
            let amt = round2(rng.uniform(34.0, 62.0));
            b.shop(CHK, day, amt, "FUELSTOP 1182", Some("FuelStop"), "TRANSPORTATION", "TRANSPORTATION_GAS", "in store")?;
        }
        if rng.random() < 0.09 {
            let &(nm, m) = rng.choice(&SHOPS);
            let acc = pick(&mut rng, 0.5);
            let amt = round2(rng.uniform(18.0, 140.0));
            b.shop(acc, day, amt, nm, Some(m), "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES", "online")?;
        }
        if rng.random() < 0.06 {
            let &(nm, m) = rng.choice(&FUN);
            let amt = round2(rng.uniform(12.0, 58.0));
            b.shop(CHK, day, amt, nm, Some(m), "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT", "in store")?;
        }
        if rng.random() < 0.03 {
            let amt = round2(rng.uniform(15.0, 48.0));
            b.shop(CHK, day, amt, "QUICKCUTS BARBER", Some("QuickCuts"), "PERSONAL_CARE", "PERSONAL_CARE_HAIR_AND_BEAUTY", "in store")?;
        }
        day = day.add_days(1)?;
    }

    b.add(CHK, as_of, 23.40, "CAFE LUNA", Some("Cafe Luna"), "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT", "in store", 1)?;
    b.add(CARD, as_of, 61.18, "FRESHMART #0412", Some("FreshMart"), "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES", "in store", 1)?;

    b.shop(CARD, ago(45)?, 20.00, "PROMPTLY AI", Some("Promptly"), "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES", "online")?;
    b.shop(CARD, ago(14)?, 20.00, "PROMPTLY AI", Some("Promptly"), "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES", "online")?;
    b.shop(CHK, ago(9)?, -35.00, "PROMPTLY PAYOUT ACH", None, "INCOME", "INCOME_OTHER_INCOME", "other")?;
    b.shop(CHK, ago(20)?, -5.00, "NOTEWISE AI REFUND", Some("Notewise"), "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES", "online")?;
    b.shop(CARD, ago(25)?, 349.00, "VOLTFORGE COMPONENTS", Some("VoltForge"), "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS", "online")?;
    b.shop(CHK, ago(6)?, 120.00, "COSTBOX WHOLESALE #88", Some("Costbox"), "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES", "in store")?;

    {
        let mut st = conn.prepare("INSERT INTO transactions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)")?;
        for (i, t) in b.txns.iter().enumerate() {
            st.execute(params![format!("txn_syn_{:05}", i + 1), t.acc, ITEM, t.day.iso(), t.authorized.iso(), t.amount.0, "USD",
                t.name, t.merchant, t.pending, None::<&str>, t.cat, t.detail, t.channel, stamp])?;
        }
    }

    let accs = [CHK, SAV, CARD];
    let finals = [Cents(224_621), Cents(85_000), Cents(231_042)];
    let mut by_day: HashMap<(&str, Day), Cents> = HashMap::new();
    let mut pending_out = [Cents(0); 3];
    for t in &b.txns {
        if t.pending != 0 {
            let k = accs.iter().position(|a| *a == t.acc).unwrap_or(0);
            pending_out[k] = pending_out[k].checked_add(t.amount)?;
        } else {
            let e = by_day.entry((t.acc, t.day)).or_insert(Cents(0));
            *e = e.checked_add(t.amount)?;
        }
    }
    let limit = Cents(500_000);
    for days_ago in 0..3 {
        let f = stamp_of(as_of.add_days(-days_ago)?);
        for (k, &acc) in accs.iter().enumerate() {
            let mut bal = finals[k];
            for back in 0..days_ago {
                let flow = by_day.get(&(acc, as_of.add_days(-back)?)).copied().unwrap_or(Cents(0));
                bal = if acc == CARD { bal.checked_sub(flow)? } else { bal.checked_add(flow)? };
            }
            let held = if days_ago == 0 { pending_out[k] } else { Cents(0) };
            if acc == CARD {
                let avail = limit.checked_sub(bal)?.checked_sub(held)?;
                conn.execute("INSERT INTO balances VALUES(?,?,?,?,?,?)", params![acc, f, bal.0, avail.0, limit.0, "USD"])?;
            } else {
                let avail = bal.checked_sub(held)?;
                conn.execute("INSERT INTO balances VALUES(?,?,?,?,?,?)", params![acc, f, bal.0, avail.0, None::<i64>, "USD"])?;
            }
        }
        conn.execute("INSERT INTO sync_runs(item_id, started_at, finished_at, ok, added, modified, removed, error_code) VALUES(?,?,?,?,?,?,?,?)",
                     params![ITEM, f, f, 1, 12, 1, 0, None::<&str>])?;
    }
    conn.execute_batch("COMMIT")?;
    drop(conn);
    std::fs::set_permissions(path, std::os::unix::fs::PermissionsExt::from_mode(0o600))?;
    Ok(Counts { transactions: b.txns.len(), accounts: 3, payday_anchor: *paydays.last().expect("a payday every 14 days") })
}

const DECIMAL_ZEROS: [u32; 76] = [
    0x30, 0x660, 0x6f0, 0x7c0, 0x966, 0x9e6, 0xa66, 0xae6, 0xb66, 0xbe6, 0xc66, 0xce6, 0xd66, 0xde6, 0xe50, 0xed0, 0xf20,
    0x1040, 0x1090, 0x17e0, 0x1810, 0x1946, 0x19d0, 0x1a80, 0x1a90, 0x1b50, 0x1bb0, 0x1c40, 0x1c50, 0xa620, 0xa8d0, 0xa900,
    0xa9d0, 0xa9f0, 0xaa50, 0xabf0, 0xff10, 0x104a0, 0x10d30, 0x10d40, 0x11066, 0x110f0, 0x11136, 0x111d0, 0x112f0, 0x11450,
    0x114d0, 0x11650, 0x116c0, 0x116d0, 0x116da, 0x11730, 0x118e0, 0x11950, 0x11bf0, 0x11c50, 0x11d50, 0x11da0, 0x11f50,
    0x16130, 0x16a60, 0x16ac0, 0x16b50, 0x16d70, 0x1ccf0, 0x1d7ce, 0x1d7d8, 0x1d7e2, 0x1d7ec, 0x1d7f6, 0x1e140, 0x1e2f0,
    0x1e4f0, 0x1e5f1, 0x1e950, 0x1fbf0,
];

fn py_decimal(c: char) -> Option<u32> {
    let c = c as u32;
    let i = DECIMAL_ZEROS.partition_point(|&z| z <= c).checked_sub(1)?;
    (c - DECIMAL_ZEROS[i] < 10).then(|| c - DECIMAL_ZEROS[i])
}

fn py_space(c: char) -> bool {
    c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
}

fn py_int_words(s: &str) -> Option<Vec<u32>> {
    let t: String = s.chars().map(|c| if py_space(c) { ' ' } else { py_decimal(c).map_or(c, |d| char::from(b'0' + d as u8)) }).collect();
    let t = t.trim_matches(' ');
    let body = t.strip_prefix(['+', '-']).unwrap_or(t);
    if body.is_empty() || body.starts_with('_') || body.ends_with('_') || body.contains("__") {
        return None;
    }
    let digits: Vec<u32> = body.chars().filter(|&c| c != '_').map(|c| c.to_digit(10)).collect::<Option<_>>()?;
    if digits.len() > 4300 {
        return None;
    }
    let mut words: Vec<u32> = Vec::new();
    for d in digits {
        let mut carry = d as u64;
        for w in words.iter_mut() {
            let v = *w as u64 * 10 + carry;
            *w = v as u32;
            carry = v >> 32;
        }
        if carry > 0 {
            words.push(carry as u32);
        }
    }
    Some(words)
}

const HELP: &str = "usage: plainbook fixture [-h] [--as-of AS_OF] [--seed SEED] path

positional arguments:
  path

options:
  -h, --help     show this help message and exit
  --as-of AS_OF
  --seed SEED";

enum Arg<'a> {
    Pos,
    Opt(&'static str, Option<&'a str>),
    Unknown,
}

fn negative_number(a: &str) -> bool {
    let d = |s: &str| s.chars().all(|c| py_decimal(c).is_some());
    let r = &a[1..];
    (!r.is_empty() && d(r)) || r.split_once('.').is_some_and(|(i, f)| d(i) && !f.is_empty() && d(f))
}

fn classify(a: &str) -> Result<Arg<'_>, String> {
    const OPTS: [&str; 4] = ["-h", "--help", "--as-of", "--seed"];
    if !a.starts_with('-') {
        return Ok(Arg::Pos);
    }
    if let Some(o) = OPTS.iter().find(|o| **o == a) {
        return Ok(Arg::Opt(o, None));
    }
    if a.len() == 1 {
        return Ok(Arg::Pos);
    }
    let (head, explicit) = match a.split_once('=') {
        Some((h, v)) => (h, Some(v)),
        None => (a, None),
    };
    if let Some(o) = OPTS.iter().find(|o| **o == head) {
        return Ok(Arg::Opt(o, explicit));
    }
    if a.starts_with("--") {
        let hits: Vec<&str> = OPTS[1..].iter().copied().filter(|o| o.starts_with(head)).collect();
        match hits.as_slice() {
            [one] => return Ok(Arg::Opt(one, explicit)),
            [] => {}
            many => return Err(format!("ambiguous option: {head} could match {}", many.join(", "))),
        }
    }
    if negative_number(a) || a.contains(' ') {
        return Ok(Arg::Pos);
    }
    Ok(Arg::Unknown)
}

struct Parsed {
    path: String,
    as_of: Option<String>,
    seed: Vec<u32>,
}

fn parse(args: &[String]) -> Result<Parsed, i32> {
    let err = |m: String| usage("fixture", &m);
    let (mut path, mut as_of, mut seed) = (None, None, vec![7u32]);
    let mut extras: Vec<&str> = Vec::new();
    let mut i = 0;
    let mut rest_positional = false;
    while i < args.len() {
        let a = args[i].as_str();
        i += 1;
        let kind = if rest_positional { Arg::Pos } else if a == "--" { rest_positional = true; continue } else { classify(a).map_err(err)? };
        match kind {
            Arg::Pos if path.is_none() => path = Some(a.to_string()),
            Arg::Pos | Arg::Unknown => extras.push(a),
            Arg::Opt("-h" | "--help", _) => {
                println!("{HELP}");
                return Err(0);
            }
            Arg::Opt(name, explicit) => {
                let value = match explicit {
                    Some(v) => v,
                    None => match args.get(i).map(|s| s.as_str()) {
                        Some(v) if v != "--" && matches!(classify(v), Ok(Arg::Pos)) => {
                            i += 1;
                            v
                        }
                        _ => return Err(err(format!("argument {name}: expected one argument"))),
                    },
                };
                if name == "--seed" {
                    seed = py_int_words(value).ok_or_else(|| err(format!("argument --seed: invalid int value: '{value}'")))?;
                } else {
                    as_of = Some(value.to_string());
                }
            }
        }
    }
    let Some(path) = path else { return Err(err("the following arguments are required: path".into())) };
    if !extras.is_empty() {
        return Err(err(format!("unrecognized arguments: {}", extras.join(" "))));
    }
    Ok(Parsed { path, as_of, seed })
}

fn today() -> Result<Day, DayError> {
    Ok(crate::clock::Now::system().date())
}

pub fn cli(args: &[String]) -> i32 {
    let p = match parse(args) {
        Ok(p) => p,
        Err(code) => return code,
    };
    let as_of = match p.as_of.as_deref().filter(|s| !s.is_empty()) {
        Some(s) => match Day::parse_iso(s) {
            Ok(d) => d,
            Err(_) => {
                eprintln!("ValueError: Invalid isoformat string: '{s}'");
                return 1;
            }
        },
        None => match today() {
            Ok(d) => d,
            Err(e) => {
                eprintln!("{}", Error::Date(e));
                return 1;
            }
        },
    };
    match build(&p.path, as_of, &p.seed) {
        Ok(counts) => {
            println!("wrote {}: {counts}", p.path);
            0
        }
        Err(e) => {
            eprintln!("{e}");
            1
        }
    }
}
