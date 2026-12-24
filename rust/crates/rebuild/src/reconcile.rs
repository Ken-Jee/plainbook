use crate::Error;
use crate::engine::{self, CADENCES, LIVE_LINKS, Projection, daily_balances, receipt_counts, value_str};
use crate::py::{self, FastIndexMap, NULL, Py, add_days, truthy};
use crate::taxonomy::Taxonomy;
use crate::tx::Tx;
use indexmap::IndexMap;
use money_core::{Cents, Day};
use serde_json::{Value, json};
use foldhash::{HashMap, HashMapExt, HashSet, HashSetExt};
use std::collections::BTreeSet;

pub const SNAPSHOT_TOL: Cents = Cents(100);
pub const SNAPSHOT_LAG_DAYS: [i64; 2] = [2, 3];

pub struct ReceiptSide {
    pub receipts: IndexMap<i64, Value>,
    pub links: Vec<Value>,
}

pub struct StatementSide<'a> {
    pub billers: BTreeSet<String>,
    pub not_tracked: &'a BTreeSet<String>,
    pub bill_keys: Vec<String>,
    pub open: Vec<String>,
}

pub struct Inputs<'a> {
    pub txns: &'a [Tx<'a>],
    pub accounts: &'a [Value],
    pub tax: &'a Taxonomy,
    pub as_of: Day,
    pub ts: &'a Value,
    pub safe: &'a Value,
    pub refs: &'a [String],
    pub history: &'a HashMap<String, Vec<Value>>,
    pub recurring: &'a [Value],
    pub bank_amounts: &'a FastIndexMap<String, Cents>,
    pub receipts: &'a ReceiptSide,
    pub splits: &'a [Value],
    pub statements: StatementSide<'a>,
    pub folders: &'a Value,
    pub projection: &'a Projection,
    pub plan: &'a Value,
}

pub(crate) fn check(id: &str, label: &str, ok: bool, detail: String, basis: &str) -> Value {
    json!({"id": id, "label": label, "ok": ok, "detail": detail, "basis": basis})
}

fn iso_day(s: &str) -> Option<Day> {
    let b = s.as_bytes();
    let shape = b.len() == 10 && b.iter().enumerate().all(|(i, c)| if i == 4 || i == 7 { *c == b'-' } else { c.is_ascii_digit() });
    if shape { Day::parse_iso(s).ok() } else { None }
}

fn snapshot_day(fetched_at: &Value) -> Option<Day> {
    Day::parse_iso(py::head(&value_str(fetched_at), 10)).ok()
}

fn late_rows<'t, 'a>(txns: &[(&'t Tx<'a>, Option<(i128, bool)>)], fetched_at: &Value) -> Vec<&'t Tx<'a>> {
    let Some((at, at_aware)) = py::datetime_iso(&value_str(fetched_at).replace('Z', "+00:00")) else { return vec![] };
    txns.iter().filter(|(_, up)| matches!(up, Some((up, aware)) if *aware == at_aware && *up > at)).map(|(t, _)| *t).collect()
}

fn updated_at(v: &Value) -> Option<(i128, bool)> {
    let s = match v {
        Value::String(s) => std::borrow::Cow::Borrowed(s.as_str()),
        v => std::borrow::Cow::Owned(engine::str_or_empty(v)),
    };
    if s.contains('Z') { py::datetime_iso(&s.replace('Z', "+00:00")) } else { py::datetime_iso(&s) }
}

pub fn reconcile(x: &Inputs) -> Result<Value, Error> {
    let (txns, tax, as_of, ts) = (x.txns, x.tax, x.as_of, x.ts);
    let mut checks: Vec<Value> = Vec::new();

    let months: Vec<&str> = py::arr(ts.at("months")).iter().filter_map(Value::as_str).collect();
    let month_set: HashSet<&str> = months.iter().copied().collect();
    let mut by_month_txns: HashMap<&str, Vec<&Tx>> = HashMap::new();
    let mut own: HashMap<&str, HashMap<&str, Cents>> = HashMap::new();
    for t in txns {
        let m = engine::month_of(t.date);
        by_month_txns.entry(m).or_default().push(t);
        if t.spend && month_set.contains(m) {
            let e = own.entry(m).or_default().entry(t.category).or_insert(Cents::ZERO);
            *e = py::sub(*e, t.amount)?;
        }
    }
    let (mut bad_months, mut bad_nodes) = (0, 0);
    let empty_vec: Vec<&Tx> = Vec::new();
    let empty_own: HashMap<&str, Cents> = HashMap::new();
    for &m in &months {
        let in_month = by_month_txns.get(m).unwrap_or(&empty_vec);
        let total = py::sum(in_month.iter().filter(|t| !engine::NOT_COUNTED.contains(&t.role_with(tax))).map(|t| t.amount))?;
        let bm = py::obj(ts.at("by_month").at(m));
        let spend = py::sum(bm.iter().filter(|(n, _)| tax.depth(n) == 0).map(|(_, v)| Cents(py::int_of(v))))?;
        let recon = py::sub(py::add(ts.at("income_by_month").c(m), ts.at("transfers_by_month").c(m))?, spend)?;
        let n_roles = in_month.iter().filter(|t| t.role_with(tax) == "income").count()
            + in_month.iter().filter(|t| t.role_with(tax) == "transfer").count()
            + in_month.iter().filter(|t| engine::NOT_COUNTED.contains(&t.role_with(tax))).count()
            + in_month.iter().filter(|t| t.spend).count();
        if recon != total || n_roles != in_month.len() {
            bad_months += 1;
        }
        let om = own.get(m).unwrap_or(&empty_own);
        let mut nids: HashSet<&str> = bm.keys().map(String::as_str).collect();
        nids.extend(om.keys().copied());
        for nid in nids {
            let kids = py::sum(tax.child_ids(nid).iter().map(|c| bm.c(c)))?;
            if bm.c(nid) != py::add(om.get(nid).copied().unwrap_or(Cents::ZERO), kids)? {
                bad_nodes += 1;
            }
        }
    }
    checks.push(check("partition", "Every transaction counted once", bad_months == 0 && bad_nodes == 0,
        format!("{} months checked, {bad_months} off; {bad_nodes} nodes not equal to own rows + children", months.len()),
        "income + transfers − spend equals active transaction amounts; replaced pending rows and charges dated after today remain in their own non-counting bucket; every category equals its own rows plus subcategories"));

    let ids: Vec<&str> = txns.iter().map(|t| t.id).collect();
    let mut pend_ids: HashSet<&str> = txns.iter().filter(|t| t.pending && t.role_with(tax)!="superseded").map(|t| t.id).collect();
    pend_ids.extend(txns.iter().filter(|t| t.pending && t.role_with(tax)!="superseded").filter_map(|t| t.split_of));
    let twins = txns
        .iter()
        .filter(|t| !t.pending && t.pending_transaction_id.is_some_and(|p| pend_ids.contains(p)))
        .count();
    let dup = ids.len() - ids.iter().collect::<HashSet<_>>().len();
    let posted = || txns.iter().filter(|t| !t.pending && t.split_of.is_none());
    let mut posted_sig: HashMap<(&str, &str, Cents), usize> = HashMap::new();
    for t in posted() {
        *posted_sig.entry((t.account_id, t.date, t.amount)).or_insert(0) += 1;
    }
    let mut lookalike = 0;
    let mut named: HashSet<(&str, &str, Cents, String)> = HashSet::new();
    for t in posted().filter(|t| posted_sig[&(t.account_id, t.date, t.amount)] > 1) {
        lookalike += 1;
        named.insert((t.account_id, t.date, t.amount, t.targets.name.to_lowercase()));
    }
    lookalike -= named.len();
    let wanted: HashSet<(&str, Cents, &str)> = txns.iter().filter(|p| p.pending).map(|p| (p.account_id, p.amount, p.merchant_key)).collect();
    let mut posted_by: HashMap<(&str, Cents, &str), Vec<Day>> = HashMap::new();
    for q in txns.iter().filter(|q| !q.pending) {
        let (key, day) = ((q.account_id, q.amount, q.merchant_key), q.day()?);
        if wanted.contains(&key) {
            posted_by.entry(key).or_default().push(day);
        }
    }
    let mut unlinked = 0;
    for p in txns.iter().filter(|p| p.pending) {
        let pd = p.day()?;
        if posted_by
            .get(&(p.account_id, p.amount, p.merchant_key))
            .is_some_and(|ds| ds.iter().any(|q| (0..=5).contains(&q.days_since(pd))))
        {
            unlinked += 1;
        }
    }
    let n_pending = txns
        .iter()
        .filter(|t| t.pending)
        .map(|t| t.bank_id())
        .collect::<HashSet<_>>()
        .len();
    checks.push(check("pending", "Pending never counted twice", twins == 0 && dup == 0,
        format!("{n_pending} pending, {twins} with a posted twin, {dup} duplicate ids; notes: {lookalike} look-alike posted rows, {unlinked} pending rows resembling a posted one"),
        "a posted transaction whose pending version is still in the store would count twice; the notes are worth a look, not failures"));

    let (mut off, mut inconsistent, mut compared, mut lagged) = (0, 0, 0, 0);
    let mut lag_accts: HashSet<&str> = HashSet::new();
    let mut by_acct: HashMap<&str, Vec<&Tx>> = HashMap::new();
    for t in txns {
        by_acct.entry(t.account_id).or_default().push(t);
    }
    let mut stamps: HashMap<&str, Option<(i128, bool)>> = HashMap::new();
    for a in x.accounts {
        let own_t = by_acct.get(a.s("account_id")).unwrap_or(&empty_vec);
        let credit = a.s("type") == "credit";
        let sign = if credit { -1 } else { 1 };
        let current = a.c("current_cents");
        let hist = daily_balances(current, own_t, as_of, 400, credit)?;
        if hist.last().expect("hist").1 != current {
            off += 1;
        }
        let mut flows: HashMap<Day, Cents> = HashMap::new();
        let mut odd: HashMap<&str, Cents> = HashMap::new();
        for t in own_t.iter().filter(|t| !t.pending) {
            let key = py::head(t.date, 10);
            let e = match iso_day(key) {
                Some(d) => flows.entry(d).or_insert(Cents::ZERO),
                None => odd.entry(key).or_insert(Cents::ZERO),
            };
            *e = py::add(*e, t.amount)?;
        }
        for w in hist.windows(2) {
            let ((_, b0), (d1, b1)) = (&w[0], &w[1]);
            if py::sub(*b1, *b0)? != Cents(sign * flows.get(d1).copied().unwrap_or(Cents::ZERO).0) {
                inconsistent += 1;
                break;
            }
        }
        let eod: HashMap<Day, Cents> = hist.iter().copied().collect();
        let first = hist[0].0;
        let posted: Vec<(&Tx, Option<(i128, bool)>)> = own_t
            .iter()
            .filter(|t| !t.pending)
            .map(|t| {
                let up = match t.updated_at.as_str() {
                    Some(s) => *stamps.entry(s).or_insert_with(|| updated_at(t.updated_at)),
                    None => updated_at(t.updated_at),
                };
                (*t, up)
            })
            .collect();
        // Investments and loans change value without a transaction, so their past balances cannot be walked back.
        // Nor can a card's whose bank gave both signs: which of the two was debt is not known.
        let snaps = x.history.get(a.s("account_id")).map(Vec::as_slice).unwrap_or(&[]);
        let unsigned = a.t("owed_unsigned");
        let gave = |sign: i64| snaps.iter().any(|s| s.i("current_cents").signum() == sign);
        let walks = a.s("type") == "depository" || credit && !(unsigned && gave(1) && gave(-1));
        let judge = |snap: &Value, sd: Day| -> Result<&'static str, Error> {
            let cur = Cents(py::int_of(snap.at("current_cents")));
            let cur = if unsigned { Cents(cur.0.abs()) } else { cur };
            let late = late_rows(&posted, snap.at("fetched_at"));
            let mut cands = Vec::new();
            for day in [sd, add_days(sd, -1)?] {
                let Some(&e) = eod.get(&day) else { continue };
                let iso = day.iso();
                cands.push(e);
                let lag = py::sum(late.iter().filter(|t| py::head(t.date, 10) <= iso.as_str()).map(|t| t.amount))?;
                if lag != Cents::ZERO {
                    cands.push(py::sub(e, Cents(sign * lag.0))?);
                }
            }
            if cands.iter().any(|c| (*c - cur).0.abs() <= SNAPSHOT_TOL.0) {
                return Ok("ok");
            }
            for k in SNAPSHOT_LAG_DAYS {
                if let Some(&e) = eod.get(&add_days(sd, -k)?)
                    && (e - cur).0.abs() <= SNAPSHOT_TOL.0 {
                        return Ok("lag");
                    }
            }
            Ok("off")
        };
        for snap in snaps.iter().filter(|_| walks) {
            let Some(sd) = snapshot_day(snap.at("fetched_at")) else { continue };
            if snap.at("current_cents").is_null() || sd < first || sd >= as_of {
                continue;
            }
            compared += 1;
            match judge(snap, sd)? {
                "off" => off += 1,
                "lag" => { lagged += 1; lag_accts.insert(a.s("account_id")); }
                _ => {}
            }
        }
    }
    checks.push(check("balances", "Balances match the bank", off == 0 && inconsistent == 0,
        format!("{} accounts, {compared} past snapshots compared, {off} off, {inconsistent} accounts with an inconsistent walk-back; notes: {lagged} snapshots on {} accounts matched {}-{} days behind the rows (bank lag)",
                x.accounts.len(), lag_accts.len(), SNAPSHOT_LAG_DAYS[0], SNAPSHOT_LAG_DAYS[1]),
        "the balance shown is the bank's latest figure; for cash accounts and cards, walking it back through the posted transactions reproduces the bank's earlier snapshots (on the fetch's day or the day before, leaving out rows the bank posted, back-dated, after that fetch). A snapshot that matches only 2-3 days earlier is the bank's balance trailing rows the feed already had: a note, not a failure"));

    let (mut sign_bad, mut holds) = (0, 0);
    for a in x.accounts {
        let (cur, avail, lim) = (a.at("current_cents"), a.at("available_cents"), a.at("limit_cents"));
        let own_pending = py::sum(by_acct.get(a.s("account_id")).unwrap_or(&empty_vec).iter().filter(|t| t.pending).map(|t| -t.amount))?;
        if a.s("type") == "credit" && !cur.is_null() && !avail.is_null() && truthy(lim) {
            let (c, v, l) = (Cents(py::int_of(cur)), Cents(py::int_of(avail)), Cents(py::int_of(lim)));
            if ((l - c - v) - own_pending).0.abs() > 100 && (l - c - v).0.abs() > 100 {
                sign_bad += 1;
            }
        } else if a.s("type") == "depository" && !cur.is_null() && !avail.is_null() {
            let (c, v) = (Cents(py::int_of(cur)), Cents(py::int_of(avail)));
            if v > c + Cents(100) && ((c - own_pending) - v).0.abs() > 100 {
                sign_bad += 1;
            } else if (c - own_pending) - v > Cents(100) {
                holds += 1;
            }
        }
    }
    checks.push(check("signs", "Card and checking signs verified", sign_bad == 0,
        format!("{} accounts, {sign_bad} inconsistent; notes: {holds} with a hold beyond the pending charges", x.accounts.len()),
        "a card's limit − owed = available (pending aside); checking available ≤ current, unless pending deposits make up the difference (a wrong balance figure is caught by the snapshot walk-back)"));

    let safe = x.safe;
    if truthy(safe) {
        let bills = py::arr(safe.at("bills"));
        let by_series: HashMap<&str, &Value> =
            x.recurring.iter().filter(|r| r.t("series_key")).map(|r| (r.s("series_key"), r)).collect();
        let mut by_mk: HashMap<&str, Vec<&Tx>> = HashMap::new();
        for t in txns {
            by_mk.entry(t.merchant_key).or_default().push(t);
        }
        let first_of = |b: &Value, a: &str, z: &str| -> Value { if b.t(a) { b.at(a).clone() } else { b.at(z).clone() } };
        let keys: Vec<(String, Value)> = bills
            .iter()
            .map(|b| {
                let k = if b.t("series_key") { value_str(b.at("series_key")) } else { format!("bill:{}", value_str(b.at("bill_id"))) };
                (k, first_of(b, "orig_date", "date"))
            })
            .collect();
        let mut double = 0;
        for b in bills {
            if !b.t("series_key") || !b.t("date") {
                continue;
            }
            let sk = b.s("series_key");
            let ser = by_series.get(sk).copied();
            let mk = match ser.filter(|s| s.t("merchant_key")) {
                Some(s) => s.s("merchant_key"),
                None => sk.rsplit_once('|').map_or(sk, |(a, _)| a),
            };
            let tol = ser
                .and_then(|s| s.at("cadence").as_str())
                .and_then(|c| CADENCES.iter().find(|x| x.0 == c))
                .map_or(5, |x| x.2);
            let due = py::day_of(b.at("date"))?;
            let right_size = |amount: Cents| {
                ser.is_none_or(|s| {
                    let typ = s.c("typical_cents").0;
                    if s.t("band") { (amount.0.abs() - typ).abs() as f64 <= 0.12 * typ as f64 + 100.0 } else { crate::engine::pays_bill(s, -amount) }
                })
            };
            let mut hit = false;
            for t in by_mk.get(mk).unwrap_or(&empty_vec) {
                if t.amount >= Cents::ZERO {
                    continue;
                }
                let td = t.day()?;
                if td.days_since(due).abs() <= tol && (t.pending || td <= as_of)
                    && right_size(t.amount)
                {
                    hit = true;
                    break;
                }
            }
            if hit {
                double += 1;
            }
        }
        let payees: Vec<(String, Value)> =
            bills.iter().map(|b| (py::strip(b.s("merchant")).to_lowercase(), first_of(b, "orig_date", "date"))).collect();
        let distinct = |v: &[(String, Value)]| v.iter().map(|(a, b)| (a.clone(), b.to_string())).collect::<HashSet<_>>().len();
        let same_payee = payees.len() - distinct(&payees);
        let n_keys = distinct(&keys);
        let ok = keys.len() == n_keys
            && py::sum(bills.iter().map(|b| b.c("amount_cents")))? == safe.c("bills_cents")
            && py::sub(safe.c("available_cents"), safe.c("bills_cents"))? == safe.c("known_safe_cents")
            && double == 0
            && same_payee == 0;
        checks.push(check("safe", "Safe to spend adds up", ok,
            format!("{} bills, {} duplicate keys, {double} already charged this cycle, {same_payee} payees listed twice", keys.len(), keys.len() - n_keys),
            "available − bills = safe; no bill counted twice, including one whose charge is already pending or posted"));
    }

    let problems = tax.check();
    let missing = x.refs.iter().filter(|c| !tax.contains(c)).count();
    let unresolved = txns.iter().filter(|t| !tax.contains(t.category)).count();
    let unconfirmed = txns.iter().filter(|t| !t.confirmed && t.spend).count();
    checks.push(check("taxonomy", "Categories resolve", problems.is_empty() && missing == 0 && unresolved == 0,
        format!("{} nodes, {} tree problems, {missing} dangling references, {unresolved} rows on a missing node, {unconfirmed} unconfirmed spend rows", tax.nodes.len(), problems.len()),
        "every category used by a row, an edit, a rule, a plan or a merchant exists in the tree"));

    let on_archived = txns.iter().filter(|t| tax.contains(t.category) && !tax.active(t.category)).count();
    let n_arch = tax.nodes.values().filter(|n| n.t("archived")).count();
    checks.push(check("archived", "No money on a retired category", on_archived == 0,
        format!("{n_arch} retired categories, {on_archived} rows still on one"),
        "a merged or archived category keeps no rows; they move to the merge target or the parent"));

    let mut groups: py::FastIndexMap<&str, Vec<&Tx>> = py::FastIndexMap::default();
    for (t, sid) in txns.iter().filter_map(|t| Some((t, t.split_of?))) {
        groups.entry(sid).or_default().push(t);
    }
    let present: HashSet<&str> = txns.iter().filter(|t| t.split_of.is_none()).map(|t| t.id).collect();
    let (mut off_sum, mut kept) = (0, 0);
    for (sid, parts) in &groups {
        let bank = match x.bank_amounts.get(*sid) {
            Some(b) => Value::from(b.0),
            None => parts[0].split_total.unwrap_or(&NULL).clone(),
        };
        let bad = bank.is_null()
            || py::sum(parts.iter().map(|p| p.amount))? != Cents(py::int_of(&bank))
            || parts.len() < 2
            || parts.iter().any(|p| p.split_total.unwrap_or(&NULL) != &bank);
        if bad {
            off_sum += 1;
        }
        if present.contains(sid) {
            kept += 1;
        }
    }
    checks.push(check("splits", "Splits add up", off_sum == 0 && kept == 0,
        format!("{} split transactions, {} parts, {off_sum} not adding up, {kept} still counted whole alongside their parts",
                groups.len(), groups.values().map(Vec::len).sum::<usize>()),
        "the parts of a split add up to the bank's amount for that transaction, and the whole row is replaced by its parts"));

    checks.extend(receipt_checks(x.receipts, x.splits, x.bank_amounts));
    checks.push(statement_check(&x.statements));
    checks.extend(crate::folders::checks(x.folders, txns, tax, ts)?);
    checks.extend(crate::planner::checks(x.projection, x.plan, safe, x.recurring)?);

    Ok(json!({"ok": checks.iter().all(|c| c.t("ok")), "checks": checks, "as_of": as_of.iso(),
              "transactions": txns.len(), "accounts": x.accounts.len()}))
}

fn statement_check(st: &StatementSide) -> Value {
    let mapped: BTreeSet<&str> = st.bill_keys.iter().map(String::as_str).collect();
    let nt: BTreeSet<&str> = st.not_tracked.iter().map(String::as_str).collect();
    let asking: BTreeSet<&str> = st.open.iter().map(String::as_str).collect();
    let billers: BTreeSet<&str> = st.billers.iter().map(String::as_str).collect();
    let homeless = billers.iter().filter(|b| !mapped.contains(*b) && !nt.contains(*b) && !asking.contains(*b)).count();
    let twice = mapped.iter().filter(|k| st.bill_keys.iter().filter(|x| x == *k).count() > 1).count();
    let stale = asking.iter().filter(|a| mapped.contains(*a) || nt.contains(*a)).count();
    let inter = |s: &BTreeSet<&str>| billers.iter().filter(|b| s.contains(*b)).count();
    check("statements", "Every statement has a home", homeless == 0 && twice == 0 && stale == 0,
        format!("{} billers with statements: {} on a bill, {} asking under Check these, {} not tracked; {homeless} with no home, {twice} on two bills, {stale} asked again after an answer",
                billers.len(), inter(&mapped), inter(&asking), inter(&nt)),
        "each biller's statements show on one bill of your list, wait as one Check these question, or were answered \"Not a bill I track\"")
}

fn receipt_checks(rc: &ReceiptSide, splits: &[Value], bank_amounts: &FastIndexMap<String, Cents>) -> Vec<Value> {
    let recs = &rc.receipts;
    let links = &rc.links;
    let mine: Vec<&Value> = splits.iter().filter(|s| s.at("source").as_str() == Some("receipt")).collect();
    let mut out = Vec::new();
    let empty = json!({});
    let rec = |id: &Value| id.as_i64().and_then(|i| recs.get(&i));

    let mut rows_by: IndexMap<(String, String), Vec<&Value>> = IndexMap::new();
    for s in &mine {
        rows_by.entry((s.s("transaction_id").to_string(), s.at("receipt_id").to_string())).or_default().push(s);
    }
    let user_split: HashSet<&str> = splits.iter().filter(|s| s.at("source").as_str() != Some("receipt")).map(|s| s.s("transaction_id")).collect();
    let linked: Vec<&Value> = links
        .iter()
        .filter(|ln| ln.s("state") == "linked" && rec(ln.at("receipt_id")).is_none_or(receipt_counts))
        .collect();
    let (mut off, mut checked) = (0, 0);
    for ln in &linked {
        let tid = ln.s("transaction_id");
        let Some(&bank) = bank_amounts.get(tid) else { continue };
        checked += 1;
        let Some(r) = rec(ln.at("receipt_id")) else {
            off += 1;
            continue;
        };
        let empty_rows = Vec::new();
        let rows = rows_by.get(&(tid.to_string(), ln.at("receipt_id").to_string())).unwrap_or(&empty_rows);
        let mut bad = r.at("lines_cents") != r.at("total_cents");
        if !rows.is_empty() {
            let s: Cents = rows.iter().map(|x| x.c("amount_cents")).sum();
            bad |= !(2..=12).contains(&rows.len()) || rows.iter().any(|x| x.c("amount_cents") <= Cents::ZERO) || s != Cents(bank.0.abs()) || ln.t("category");
        } else if ln.t("category") {
            bad |= r.at("total_cents").as_i64() != Some(bank.0.abs());
        } else {
            bad |= !(r.t("kept") || user_split.contains(tid));
        }
        off += bad as usize;
    }
    let owned: HashSet<(String, String)> = linked.iter().map(|ln| (ln.s("transaction_id").to_string(), ln.at("receipt_id").to_string())).collect();
    let stray = rows_by.keys().filter(|k| !owned.contains(*k) && bank_amounts.contains_key(&k.0)).count();
    out.push(check("receipts_add_up", "Receipts add up", off == 0 && stray == 0,
        format!("{checked} linked receipts, {off} not adding up, {stray} receipt splits without their receipt"),
        "a linked receipt's lines equal its total, and the split it wrote (as stored) adds up to the bank's amount for that charge"));

    let mut per_r: HashMap<String, usize> = HashMap::new();
    let mut per_t: HashMap<&str, usize> = HashMap::new();
    for ln in links {
        if LIVE_LINKS.contains(&ln.s("state")) && receipt_counts(rec(ln.at("receipt_id")).unwrap_or(&empty)) {
            *per_r.entry(ln.at("receipt_id").to_string()).or_insert(0) += 1;
            *per_t.entry(ln.s("transaction_id")).or_insert(0) += 1;
        }
    }
    let many_t = per_r.values().filter(|&&n| n > 1).count();
    let many_r = per_t.values().filter(|&&n| n > 1).count();
    out.push(check("receipt_one_charge", "One receipt, one charge", many_t == 0 && many_r == 0,
        format!("{} receipts matched or waiting, {many_t} on more than one charge, {many_r} charges with more than one receipt", per_r.len()),
        "a receipt pays for one charge, and a charge is explained by one receipt"));

    let orphan_links = links.iter().filter(|ln| !bank_amounts.contains_key(ln.s("transaction_id"))).count();
    let orphan_splits = mine.iter().map(|s| s.s("transaction_id")).filter(|t| !bank_amounts.contains_key(*t)).collect::<HashSet<_>>().len();
    let user_orphans = user_split.iter().filter(|t| !bank_amounts.contains_key(**t)).count();
    out.push(check("receipt_orphans", "No orphan receipt links", orphan_links == 0 && orphan_splits == 0,
        format!("{} receipt links, {orphan_links} on a vanished charge, {orphan_splits} receipt splits on a vanished charge; notes: {user_orphans} of your own splits on a vanished charge", links.len()),
        "every receipt link and receipt split points at a transaction the bank still has (the twin finder moves them)"));

    let mut seen: HashMap<String, usize> = HashMap::new();
    for r in recs.values().filter(|r| receipt_counts(r)) {
        let mut ks: HashSet<String> = HashSet::new();
        if r.t("identity_key") {
            ks.insert(value_str(r.at("identity_key")));
        }
        for a in py::arr(r.at("aliases")) {
            ks.insert(format!("alias:{}", value_str(a)));
        }
        for k in ks {
            *seen.entry(k).or_insert(0) += 1;
        }
    }
    let twice = seen.values().filter(|&&n| n > 1).count();
    let counting = recs.values().filter(|r| receipt_counts(r)).count();
    out.push(check("receipt_once", "No receipt counted twice", twice == 0,
        format!("{counting} counting receipts, {twice} identity keys or aliases on more than one"),
        "a re-snapped or e-mailed copy of a purchase is a duplicate of the first receipt, never a second one"));
    out
}
