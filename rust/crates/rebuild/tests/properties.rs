use money_core::Day;
use rebuild::Stores;
use rusqlite::{Connection, OpenFlags, params};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::process::Command;

const BILL_KINDS: [&str; 3] = ["bill", "subscription", "debt_payment"];
const CADENCES: [&str; 9] = [
    "monthly",
    "semimonthly:15,31",
    "semimonthly:1,15",
    "semimonthly:6,20",
    "semimonthly:7,21",
    "weekly",
    "biweekly",
    "quarterly",
    "yearly",
];

struct Rng(u64);

impl Rng {
    fn next(&mut self) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0
    }
    fn below(&mut self, n: usize) -> usize {
        (self.next() % n as u64) as usize
    }
    fn pick<'a, T>(&mut self, xs: &'a [T]) -> &'a T {
        &xs[self.below(xs.len())]
    }
}

struct Demo(PathBuf);

impl Drop for Demo {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn demo() -> Demo {
    demo_in("props")
}

fn demo_in(name: &str) -> Demo {
    let dir = std::env::temp_dir().join(format!("rebuild-{name}-{}", std::process::id()));
    let root = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../..");
    let ok = Command::new("python3")
        .arg("tools/native_fixture.py")
        .arg(dir.join("store"))
        .arg("--native")
        .current_dir(root)
        .stdout(std::process::Stdio::null())
        .status()
        .expect("python3");
    assert!(ok.success(), "public native fixture failed");
    Demo(dir)
}

fn i(v: &Value) -> i64 {
    v.as_i64().unwrap_or_else(|| panic!("not an int: {v}"))
}

fn s(v: &Value) -> &str {
    v.as_str().unwrap_or_else(|| panic!("not a string: {v}"))
}

fn day(v: &Value) -> Day {
    Day::parse_iso(s(v)).unwrap()
}

fn occurrences(v: &Value) -> &Vec<Value> {
    v["projection"]["occurrences"].as_array().unwrap()
}

fn insert_rule(hub: &Connection, key: &str, field: &str, value: String, scope: &str, from: &str) {
    hub.execute(
        "INSERT INTO series_rules(series_key, field, value, scope, from_date, created_at) VALUES(?,?,?,?,?,?)",
        params![key, field, value, scope, from, "2026-01-01T00:00:00"],
    )
    .unwrap();
}

fn seed_rolled_amounts(hub: &Connection, rng: &mut Rng, mid: &Value) {
    let rolled: Vec<&Value> = occurrences(mid).iter().filter(|o| o["kind"] == "pay" && o["date"] != o["orig_date"]).collect();
    for _ in 0..rolled.len().min(2) {
        let o = rng.pick(&rolled);
        let scope = if rng.below(2) == 0 { "one" } else { "forward" };
        insert_rule(hub, s(&o["key"]), "amount", (50_000 + rng.below(300_000)).to_string(), scope, s(&o["orig_date"]));
    }
}

fn seed_shared_payday(hub: &Connection, rng: &mut Rng, mid: &Value) {
    let as_of = s(&mid["as_of"]);
    let mut by_key: BTreeMap<&str, Vec<&Value>> = BTreeMap::new();
    for o in occurrences(mid).iter().filter(|o| o["kind"] == "pay" && s(&o["date"]) > as_of && !o["amount_cents"].is_null()) {
        by_key.entry(s(&o["key"])).or_default().push(o);
    }
    let pairs: Vec<(&Value, &Value)> = by_key.values().flat_map(|os| os.windows(2).take(3).map(|w| (w[0], w[1]))).collect();
    if !pairs.is_empty() && rng.below(2) == 0 {
        let (a, b) = rng.pick(&pairs);
        insert_rule(hub, s(&a["key"]), "day", s(&b["date"]).to_string(), "one", s(&a["orig_date"]));
    }
}

fn shared_paydays(v: &Value) -> usize {
    let active: HashSet<&str> = v["pay"]["active"].as_array().unwrap().iter().map(|p| s(&p["key"])).collect();
    let pays = |d: &Value| occurrences(v).iter().filter(|o| o["date"] == *d && active.contains(s(&o["key"]))).count();
    v["planner"]["columns"].as_array().unwrap().iter().filter(|c| c["pay_known"] == true && pays(&c["payday"]) > 1).count()
}

fn seed_rules(hub: &Connection, rng: &mut Rng, base: &Value) {
    let occ = occurrences(base);
    if occ.is_empty() {
        return;
    }
    let pay: Vec<&Value> = occ.iter().filter(|o| o["kind"] == "pay").collect();
    if !pay.is_empty() && rng.below(3) > 0 {
        let o = rng.pick(&pay);
        insert_rule(hub, s(&o["key"]), "cadence", rng.pick(&CADENCES[..5]).to_string(), "forward", s(&o["orig_date"]));
        if rng.below(2) == 0 {
            insert_rule(hub, s(&o["key"]), "amount", (100_000 + rng.below(300_000)).to_string(), "forward", s(&o["orig_date"]));
        }
    }
    for _ in 0..rng.below(7) {
        let o = if !pay.is_empty() && rng.below(2) == 0 { *rng.pick(&pay) } else { rng.pick(occ) };
        let (key, orig) = (s(&o["key"]), s(&o["orig_date"]));
        let scope = if rng.below(2) == 0 { "one" } else { "forward" };
        let near = Day::parse_iso(orig).unwrap().add_days(rng.below(11) as i64 - 5).unwrap().iso();
        match rng.below(6) {
            0 => insert_rule(hub, key, "amount", (rng.below(400_000) as i64 - 1_000).to_string(), scope, orig),
            1 => insert_rule(hub, key, "day", near, scope, orig),
            2 => insert_rule(hub, key, "cadence", rng.pick(&CADENCES).to_string(), "forward", orig),
            3 => insert_rule(hub, key, "skip", "1".into(), "one", orig),
            4 => insert_rule(hub, key, "paycheck", rng.pick(&["paid", "-1", "+1", "1"]).to_string(), scope, orig),
            _ => insert_rule(hub, key, "category", "dining".into(), scope, orig),
        }
    }
}

fn prior_business_day(d: Day) -> Day {
    d.add_days(-(d.weekday() as i64 - 4).max(0)).unwrap()
}

fn check_balances(v: &Value, carry: bool) -> usize {
    let accounts = v["accounts"].as_array().unwrap();
    let depository: Vec<&Value> = accounts.iter().filter(|a| a["type"] == "depository").collect();
    let checking: Vec<&Value> = match depository.iter().copied().filter(|a| a["subtype"] == "checking").collect::<Vec<_>>() {
        c if !c.is_empty() => c,
        _ => depository,
    };
    let available: i64 = checking
        .iter()
        .map(|a| a["available_cents"].as_i64().or(a["current_cents"].as_i64()).unwrap_or(0))
        .sum();
    let safe = &v["safe"];
    assert_eq!(i(&safe["available_cents"]), available, "safe starts from checking's available balance");
    let due: i64 = safe["bills"].as_array().unwrap().iter().map(|b| i(&b["amount_cents"])).sum();
    assert_eq!(i(&safe["bills_cents"]), due);
    assert_eq!(i(&safe["safe_cents"]), available - due, "safe = available − bills before payday");

    let plan = &v["planner"];
    assert_eq!(plan["carry"].as_bool(), Some(carry));
    assert_eq!(i(&plan["current"]["now_cents"]), available);
    assert_eq!(i(&plan["current"]["safe_cents"]), available - due);
    let active: HashSet<&str> = v["pay"]["active"].as_array().unwrap().iter().map(|p| s(&p["key"])).collect();
    let occ = occurrences(v);
    let mut balance = available - due;
    let mut carry_known = safe["complete"].as_bool().unwrap();
    for col in plan["columns"].as_array().unwrap() {
        let payday = s(&col["payday"]);
        let pays: Vec<&Value> = occ.iter().filter(|o| o["date"] == payday && active.contains(s(&o["key"]))).collect();
        let known = !pays.is_empty() && pays.iter().all(|o| !o["amount_cents"].is_null());
        let pay: i64 = if known { pays.iter().map(|o| i(&o["amount_cents"])).sum() } else { 0 };
        assert_eq!(col["pay_known"].as_bool(), Some(known), "payday {payday}");
        if known {
            assert_eq!(i(&col["pay_cents"]), pay, "payday {payday}: pay is every paycheck landing that day");
        }
        let bills: i64 = occ
            .iter()
            .filter(|o| {
                o["column"] == payday
                    && BILL_KINDS.contains(&s(&o["kind"]))
                    && o["checking"].as_bool().unwrap_or(true)
                    && o["amount_cents"].as_i64().is_some_and(|c| c != 0)
            })
            .map(|o| i(&o["amount_cents"]))
            .sum();
        assert_eq!(i(&col["bills_cents"]), bills, "payday {payday}: bills are the occurrences assigned to it");
        let start = pay + if carry { balance } else { 0 };
        assert_eq!(i(&col["start_cents"]), start, "payday {payday}");
        assert_eq!(i(&col["known_left_cents"]), start - bills, "payday {payday}: known subtotal equation");
        let unknown = col["bills"].as_array().unwrap().iter().filter(|b| b["amount_cents"].is_null()).count();
        assert_eq!(col["unknown_bills_count"].as_u64(), Some(unknown as u64));
        let complete = known && unknown == 0 && (!carry || carry_known);
        assert_eq!(col["complete"].as_bool(), Some(complete));
        if complete {
            assert_eq!(i(&col["left_cents"]), start - bills, "payday {payday}");
        } else {
            assert!(col["left_cents"].is_null(), "incomplete remainder must not claim a safe amount");
            assert_eq!(col["state"], "incomplete");
        }
        carry_known = complete;
        balance = if carry { start - bills } else { balance + pay - bills };
        if carry {
            assert_eq!(i(&col["known_left_cents"]), balance, "payday {payday}: balance = start + every flow up to it");
        }
    }
    if carry { plan["columns"].as_array().unwrap().len() } else { 0 }
}

fn covers(r: &Value, d: &str) -> bool {
    let from = &s(&r["from_date"])[..10];
    if r["scope"] == "one" {
        return from == d;
    }
    from <= d && r["until_date"].as_str().is_none_or(|u| d <= &u[..10])
}

fn check_paydays(v: &Value) -> usize {
    let mut rolled_with_rule = 0;
    let rules = v["series_rules"].as_array().unwrap();
    let occ = occurrences(v);
    for o in occ.iter().filter(|o| o["kind"] == "pay") {
        let (key, orig) = (&o["key"], s(&o["orig_date"]));
        let mine: Vec<&Value> = rules.iter().filter(|r| r["series_key"] == *key && r["undone_at"].is_null()).collect();
        let dates: HashSet<&str> = occ.iter().filter(|x| x["key"] == *key).map(|x| s(&x["orig_date"])).collect();
        let may_snap = mine.iter().any(|r| r["scope"] == "one" && !dates.contains(&s(&r["from_date"])[..10]));
        let applied: Vec<i64> = o["rules"].as_array().unwrap().iter().map(i).collect();
        let rule = if may_snap {
            mine.iter().rev().find(|r| r["field"] == "amount" && applied.contains(&i(&r["id"])))
        } else {
            mine.iter().rev().find(|r| r["field"] == "amount" && covers(r, orig))
        };
        let expect = match rule {
            Some(r) => Some(s(&r["value"]).parse::<i64>().unwrap()),
            None => o["base_cents"].as_i64(),
        };
        assert_eq!(o["amount_cents"].as_i64(), expect, "pay {key} {orig}: the amount ignores the date it lands on");
        let moved = mine.iter().any(|r| r["field"] == "day" && r["scope"] == "one" && applied.contains(&i(&r["id"])));
        if !moved {
            let nominal = Day::parse_iso(orig).unwrap();
            let want = if ["semimonthly", "monthly"].contains(&s(&o["cadence"])) { prior_business_day(nominal) } else { nominal };
            assert_eq!(day(&o["date"]), want, "pay {key} {orig}");
            rolled_with_rule += usize::from(want != nominal && rule.is_some() && !may_snap);
        }
    }
    rolled_with_rule
}

fn check_totals(v: &Value) -> usize {
    let ts = &v["ts"];
    let nodes = ts["nodes"].as_object().unwrap();
    let mut kids: HashMap<&str, Vec<&str>> = HashMap::new();
    for (id, n) in nodes {
        if let Some(p) = n["parent_id"].as_str() {
            kids.entry(p).or_default().push(id);
        }
    }
    let txns = v["txns"].as_array().unwrap();
    let months: Vec<&str> = ts["months"].as_array().unwrap().iter().map(s).collect();
    let mut all_time: HashMap<&str, i64> = HashMap::new();
    for &m in &months {
        let (mut income, mut transfers, mut spend) = (0, 0, 0);
        let mut own: BTreeMap<&str, i64> = BTreeMap::new();
        for t in txns.iter().filter(|t| s(&t["date"]).starts_with(m)) {
            let c = i(&t["amount_cents"]);
            let later = s(&t["date"])[..10] > s(&v["as_of"])[..10];
            assert_eq!(s(&t["role"]) == "upcoming", later, "{}: only money dated after today is upcoming", t["transaction_id"]);
            match s(&t["role"]) {
                "upcoming" => {}
                "income" => income += c,
                "transfer" => transfers += c,
                _ => {
                    spend -= c;
                    *own.entry(s(&t["category"])).or_default() -= c;
                }
            }
        }
        assert_eq!(i(&ts["income_by_month"][m]), income, "{m} income");
        assert_eq!(i(&ts["transfers_by_month"][m]), transfers, "{m} transfers");
        let by = ts["by_month"][m].as_object().unwrap();
        let top: i64 = by.iter().filter(|(n, _)| nodes[n.as_str()]["depth"] == 0).map(|(_, c)| i(c)).sum();
        assert_eq!(top, spend, "{m}: top-level categories add up to the month's spend");
        let get = |n: &str| by.get(n).map_or(0, i);
        let ids: HashSet<&str> = by.keys().map(String::as_str).chain(own.keys().copied()).collect();
        for n in ids {
            let below: i64 = kids.get(n).map_or(0, |ks| ks.iter().map(|k| get(k)).sum());
            assert_eq!(get(n), own.get(n).copied().unwrap_or(0) + below, "{m} {n}: own rows + subcategories");
            *all_time.entry(n).or_default() += get(n);
        }
    }
    let current = s(&ts["current"]);
    for (id, n) in nodes {
        assert_eq!(i(&n["all_time_cents"]), all_time.get(id.as_str()).copied().unwrap_or(0), "{id} all time");
        let now = ts["by_month"].get(current).and_then(|b| b.get(id)).map_or(0, i);
        assert_eq!(i(&n["this_month_cents"]), now, "{id} this month");
    }
    months.len()
}

#[test]
fn money_properties() {
    let demo = demo();
    let store = demo.0.join("store");
    let money = Connection::open_with_flags(store.join("money.sqlite"), OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let hub = Connection::open(store.join("hub").join("hub.sqlite")).unwrap();
    let cases: usize = std::env::var("PROPERTY_CASES").map_or(40, |c| c.parse().unwrap());
    let seed: u64 = std::env::var("PROPERTY_SEED").map_or(0x5eed_a11c, |c| c.parse().unwrap());
    let mut rng = Rng(seed | 1);
    let (lo, hi) = (Day::from_ymd(2025, 1, 1).unwrap(), Day::from_ymd(2027, 1, 31).unwrap());
    let mut seen = [0; 4];
    for case in 0..cases {
        let as_of = lo.add_days(rng.below(hi.days_since(lo) as usize + 1) as i64).unwrap();
        let carry = rng.below(2) == 0;
        let tx = hub.unchecked_transaction().unwrap();
        let stores = Stores { money: &money, hub: &hub };
        let base = rebuild::rebuild_value(&stores, as_of, false).unwrap();
        seed_rules(&hub, &mut rng, &base);
        hub.execute(
            "INSERT OR REPLACE INTO settings(key, value) VALUES('planner_carry', ?)",
            [if carry { "1" } else { "0" }],
        )
        .unwrap();
        let mid = rebuild::rebuild_value(&stores, as_of, false).unwrap();
        seed_rolled_amounts(&hub, &mut rng, &mid);
        seed_shared_payday(&hub, &mut rng, &mid);
        let v = rebuild::rebuild_value(&stores, as_of, false).unwrap();
        let tag = format!("case {case} seed {seed} as_of {}", as_of.iso());
        let checks: [fn(&Value, bool) -> usize; 4] =
            [check_balances, |v, _| check_paydays(v), |v, _| check_totals(v), |v, _| shared_paydays(v)];
        for (k, check) in checks.into_iter().enumerate() {
            match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| check(&v, carry))) {
                Ok(n) => seen[k] += n,
                Err(e) => {
                    eprintln!("{tag}");
                    std::panic::resume_unwind(e);
                }
            }
        }
        tx.rollback().unwrap();
    }
    assert!(seen.iter().all(|&n| n > 0), "the cases never reached a carried column, a rolled payday with an amount rule, a month, or two paychecks on one payday: {seen:?}");
}

/// The running app keeps one copy of each transaction: a folder's rows point into `txns`.
#[test]
fn shared_folder_rows_are_the_same_rows() {
    let demo = demo_in("shared");
    let store = demo.0.join("store");
    let money = Connection::open_with_flags(store.join("money.sqlite"), OpenFlags::SQLITE_OPEN_READ_ONLY).unwrap();
    let hub = Connection::open(store.join("hub").join("hub.sqlite")).unwrap();
    let stores = Stores { money: &money, hub: &hub };
    let as_of = Day::from_ymd(2026, 7, 1).unwrap();
    let mut full = rebuild::rebuild_value(&stores, as_of, false).unwrap();
    let mut shared = rebuild::rebuild_shared(&stores, as_of, false).unwrap();
    let ids: Vec<String> = full["folders"]["rows"].as_object().unwrap().keys().cloned().collect();
    assert!(ids.len() > 100, "{} rows", ids.len());
    for id in &ids {
        assert_eq!(rebuild::folders::row(&shared, id), rebuild::folders::row(&full, id), "{id}");
        assert_eq!(rebuild::folders::row(&full, id).unwrap()["transaction_id"], json!(id));
    }
    assert!(rebuild::folders::row(&shared, "no such id").is_none());
    assert!(shared["folders"].get("rows").is_none(), "a second copy of every row");
    full["folders"].as_object_mut().unwrap().shift_remove("rows");
    shared["folders"].as_object_mut().unwrap().shift_remove("row_index");
    assert_eq!(full, shared);
}
