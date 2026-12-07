from __future__ import annotations

import os
import random
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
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
"""

ITEM = "item_synthetic_01"
CHK, SAV, CARD = "acc_chk_synthetic", "acc_sav_synthetic", "acc_card_synthetic"


def _refuse_unless_fixture(path: Path, table: str, marker: str) -> None:
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        col = "item_id" if table == "items" else "name"
        ok = conn.execute(f"SELECT 1 FROM {table} WHERE {col}=?", (marker,)).fetchone()
        conn.close()
    except sqlite3.Error:
        ok = None
    if not ok:
        raise SystemExit(f"refusing to replace {path}: not a synthetic fixture")


def build(path: Path, as_of: date | None = None, seed: int = 7, months: int = 24) -> dict:
    as_of = as_of or date.today()
    rng = random.Random(seed)
    path = Path(path)
    if path.exists():
        _refuse_unless_fixture(path, "items", ITEM)
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    stamp = datetime(as_of.year, as_of.month, as_of.day, 6, 31, tzinfo=timezone.utc).isoformat()
    start = as_of - timedelta(days=30 * months)

    conn.execute("INSERT INTO items VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                 (ITEM, "production", "plaid-access-token-synthetic", "ins_synthetic", "Example Credit Union",
                  "cursor", stamp, 1, None, None, stamp, None))
    for acc, name, official, typ, sub in [
        (CHK, "Basic Checking", "BASIC CHECKING", "depository", "checking"),
        (SAV, "Rainy Day Savings", "SAVINGS ACCOUNT", "depository", "savings"),
        (CARD, "Signature Visa", "VISA SIGNATURE", "credit", "credit card"),
    ]:
        conn.execute("INSERT INTO accounts VALUES(?,?,?,?,?,?,?)", (acc, ITEM, name, official, typ, sub, stamp))

    txns: list[tuple] = []
    n = [0]

    def add(acc, d, amount, name, merchant, cat, detail, channel="in store", pending=0):
        if d < start or d > as_of:
            return
        n[0] += 1
        txns.append((f"txn_syn_{n[0]:05d}", acc, ITEM, d.isoformat(), (d - timedelta(days=1)).isoformat(),
                     int(round(amount * 100)), "USD", name, merchant, pending, None, cat, detail, channel, stamp))

    friday = start + timedelta(days=(4 - start.weekday()) % 7)
    paydays = []
    d = friday
    while d <= as_of:
        paydays.append(d)
        d += timedelta(days=14)
    for d in paydays:
        add(CHK, d, -round(1820 + rng.uniform(-40, 60), 2), "ACME LOGISTICS PAYROLL DIR DEP", None, "INCOME", "INCOME_WAGES", "other")
    cur = date(start.year, start.month, 1)
    while cur <= as_of:
        for day, amt, name, merch, cat, det in [
            (1, 1550.00, "RIVERBEND APTS ACH PMT", "Riverbend Apartments", "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_RENT"),
            (15, 289.00, "DRIVEWELL AUTO FINANCE", "Drivewell Auto Finance", "LOAN_PAYMENTS", "LOAN_PAYMENTS_CAR_PAYMENT"),
            (12, round(rng.uniform(88, 165), 2), "SUNSHINE POWER CO BILLPAY", "Sunshine Power", "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_GAS_AND_ELECTRICITY"),
            (18, 85.00, "CELLWAVE WIRELESS AUTOPAY", "Cellwave Wireless", "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_TELEPHONE"),
            (5, 69.99, "FIBERLINE INTERNET", "Fiberline", "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_INTERNET_AND_CABLE"),
            (22, 142.30, "SHIELD AUTO INS PREM", "Shield Auto Insurance", "GENERAL_SERVICES", "GENERAL_SERVICES_INSURANCE"),
            (9, 15.99, "STREAMFLIX.COM", "Streamflix", "ENTERTAINMENT", "ENTERTAINMENT_TV_AND_MOVIES"),
            (14, 10.99, "TUNEBOX PREMIUM", "Tunebox", "ENTERTAINMENT", "ENTERTAINMENT_MUSIC_AND_AUDIO"),
            (3, 2.99, "CLOUDLOCKER STORAGE", "CloudLocker", "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES"),
            (1, 29.99, "FITLOOP MEMBERSHIP", "FitLoop", "PERSONAL_CARE", "PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS"),
            (16, 8.99, "PRIMESHOW VIDEO", "PrimeShow", "ENTERTAINMENT", "ENTERTAINMENT_TV_AND_MOVIES"),
            (25, 24.50, "PHARMAPLUS #221", "PharmaPlus", "MEDICAL", "MEDICAL_PHARMACIES_AND_SUPPLEMENTS"),
            (2, 20.00, "NOTEWISE AI SUBSCRIPTION", "Notewise", "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES"),
            (3, round(rng.uniform(10.4, 11.9), 2), "GREENBIN WASTE", None, "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_SEWAGE_AND_WASTE_MANAGEMENT"),
            (7, 2.99, "PAGEWISE BOOK CLUB", "Pagewise", "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT"),
            (24, round(rng.uniform(140, 170), 2), "CITY WATER UTILITY BILLPAY", None, "RENT_AND_UTILITIES", "RENT_AND_UTILITIES_WATER"),
            (9, 6.00, "PEDALCO BIKE SHARE", None, "TRANSPORTATION", "TRANSPORTATION_BIKES_AND_SCOOTERS"),
        ]:
            dd = cur.replace(day=day) + timedelta(days=rng.choice([0, 0, 0, 1]))
            add(CHK, dd, amt, name, merch, cat, det, "online")
        if cur >= as_of - timedelta(days=300):
            add(CHK, cur.replace(day=20), 7.99, "NEWSLY DIGITAL SUB", "Newsly", "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT", "online")
        tdate = cur.replace(day=2)
        add(CHK, tdate, 100.00, "TRANSFER TO SAVINGS ACCOUNT", None, "TRANSFER_OUT", "TRANSFER_OUT_SAVINGS", "other")
        add(SAV, tdate, -100.00, "TRANSFER FROM CHECKING", None, "TRANSFER_IN", "TRANSFER_IN_SAVINGS", "other")
        pdate = cur.replace(day=27)
        add(CHK, pdate, 150.00, "VISA SIGNATURE PAYMENT", None, "LOAN_PAYMENTS", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT", "other")
        add(CARD, pdate, -150.00, "PAYMENT - THANK YOU", None, "TRANSFER_IN", "TRANSFER_IN_ACCOUNT_TRANSFER", "other")
        add(CARD, cur.replace(day=28), round(rng.uniform(38, 46), 2), "PURCHASE INTEREST CHARGE", None, "BANK_FEES", "BANK_FEES_INTEREST_CHARGE", "other")
        if rng.random() < 0.35:
            add(CHK, cur.replace(day=rng.randint(10, 26)), 20.00, "OVERDRAFT FEE", None, "BANK_FEES", "BANK_FEES_OVERDRAFT_FEES", "other")
        cur = (cur.replace(day=28) + timedelta(days=4)).replace(day=1)

    for d in paydays:
        if as_of - timedelta(days=420) < d < as_of - timedelta(days=180):
            add(CHK, d - timedelta(days=6), -150.00, "CASHBRIDGE ADVANCE", "CashBridge", "LOAN_DISBURSEMENTS", "LOAN_DISBURSEMENTS_EWA", "online")
            add(CHK, d, 150.00, "CASHBRIDGE ADVANCE REPAY", "CashBridge", "LOAN_PAYMENTS", "LOAN_PAYMENTS_EWA", "online")
            add(CHK, d, 4.99, "CASHBRIDGE EXPRESS FEE", "CashBridge", "BANK_FEES", "BANK_FEES_OTHER_BANK_FEES", "online")
    add(CARD, as_of - timedelta(days=40), 189.99, "PARTSHIVE ELECTRONICS", "PartsHive", "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS", "online")
    add(CARD, as_of - timedelta(days=33), -45.00, "PARTSHIVE ELECTRONICS REFUND", "PartsHive", "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS", "online")
    add(CARD, as_of - timedelta(days=52), 3.12, "FOREIGN TRANSACTION FEE", None, "BANK_FEES", "BANK_FEES_FOREIGN_TRANSACTION_FEES", "other")
    add(CHK, as_of - timedelta(days=20), 60.00, "ZELLE PAYMENT TO SAM Q", None, "TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER", "other")
    add(CHK, as_of - timedelta(days=11), 850.00, "ZELLE PAYMENT TO SAM Q", None, "TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER", "other")

    day = start
    groc = [("FRESHMART #0412", "FreshMart"), ("COSTBOX WHOLESALE #88", "Costbox")]
    dine = [("TACO ORBIT", "Taco Orbit"), ("BURGER BARN 3391", "Burger Barn"), ("CAFE LUNA", "Cafe Luna"),
            ("SUSHI GO EXPRESS", "Sushi Go"), ("DOORDISH*PIZZA PLANET", "Pizza Planet")]
    shop = [("MEGAMART ONLINE", "Megamart"), ("ZAPPY SHOES", "Zappy"), ("HOMEBASE DEPOT 0771", "Homebase Depot")]
    fun = [("CINEPLEX 14", "Cineplex"), ("STEAMY GAMES", "Steamy Games"), ("BOWL-O-RAMA", "Bowl-O-Rama")]
    coffee = [("BEAN THERE COFFEE", "Bean There"), ("DRIPWORKS ESPRESSO", "Dripworks")]
    fast = [("BURGER BARN 3391", "Burger Barn"), ("TACO ORBIT", "Taco Orbit")]
    while day <= as_of:
        wd = day.weekday()
        if wd < 5 and rng.random() < 0.3:
            nm, m = rng.choice(coffee)
            add(CARD if rng.random() < 0.5 else CHK, day, round(rng.uniform(3.5, 7.8), 2), nm, m, "FOOD_AND_DRINK", "FOOD_AND_DRINK_COFFEE")
        if rng.random() < 0.18:
            nm, m = rng.choice(fast)
            add(CHK, day, round(rng.uniform(7, 19), 2), nm, m, "FOOD_AND_DRINK", "FOOD_AND_DRINK_FAST_FOOD")
        if wd in (5, 2) and rng.random() < 0.85:
            nm, m = rng.choice(groc)
            acc = CARD if rng.random() < 0.3 else CHK
            add(acc, day, round(rng.uniform(42, 135), 2), nm, m, "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES")
        if rng.random() < 0.42:
            nm, m = rng.choice(dine)
            acc = CARD if rng.random() < 0.4 else CHK
            add(acc, day, round(rng.uniform(8, 46), 2), nm, m, "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT",
                "online" if nm.startswith("DOORDISH") else "in store")
        if wd == 1 and rng.random() < 0.8:
            add(CHK, day, round(rng.uniform(34, 62), 2), "FUELSTOP 1182", "FuelStop", "TRANSPORTATION", "TRANSPORTATION_GAS")
        if rng.random() < 0.09:
            nm, m = rng.choice(shop)
            add(CARD if rng.random() < 0.5 else CHK, day, round(rng.uniform(18, 140), 2), nm, m, "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES", "online")
        if rng.random() < 0.06:
            nm, m = rng.choice(fun)
            add(CHK, day, round(rng.uniform(12, 58), 2), nm, m, "ENTERTAINMENT", "ENTERTAINMENT_OTHER_ENTERTAINMENT")
        if rng.random() < 0.03:
            add(CHK, day, round(rng.uniform(15, 48), 2), "QUICKCUTS BARBER", "QuickCuts", "PERSONAL_CARE", "PERSONAL_CARE_HAIR_AND_BEAUTY")
        day += timedelta(days=1)

    add(CHK, as_of, 23.40, "CAFE LUNA", "Cafe Luna", "FOOD_AND_DRINK", "FOOD_AND_DRINK_RESTAURANT", pending=1)
    add(CARD, as_of, 61.18, "FRESHMART #0412", "FreshMart", "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES", pending=1)

    add(CARD, as_of - timedelta(days=45), 20.00, "PROMPTLY AI", "Promptly", "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES", "online")
    add(CARD, as_of - timedelta(days=14), 20.00, "PROMPTLY AI", "Promptly", "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES", "online")
    add(CHK, as_of - timedelta(days=9), -35.00, "PROMPTLY PAYOUT ACH", None, "INCOME", "INCOME_OTHER_INCOME", "other")
    add(CHK, as_of - timedelta(days=20), -5.00, "NOTEWISE AI REFUND", "Notewise", "GENERAL_SERVICES", "GENERAL_SERVICES_OTHER_GENERAL_SERVICES", "online")
    add(CARD, as_of - timedelta(days=25), 349.00, "VOLTFORGE COMPONENTS", "VoltForge", "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_ELECTRONICS", "online")
    add(CHK, as_of - timedelta(days=6), 120.00, "COSTBOX WHOLESALE #88", "Costbox", "FOOD_AND_DRINK", "FOOD_AND_DRINK_GROCERIES")

    conn.executemany("INSERT INTO transactions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", txns)

    finals = {CHK: 224621, SAV: 85000, CARD: 231042}
    by_day: dict[tuple, int] = {}
    pending_out = {CHK: 0, SAV: 0, CARD: 0}
    for t in txns:
        acc, d, amt, pend = t[1], t[3], t[5], t[9]
        if pend:
            pending_out[acc] += amt
        else:
            by_day[(acc, d)] = by_day.get((acc, d), 0) + amt
    for days_ago in (0, 1, 2):
        f = (datetime.combine(as_of, datetime.min.time(), tzinfo=timezone.utc) - timedelta(days=days_ago)
             + timedelta(hours=6, minutes=31)).isoformat()
        for acc in (CHK, SAV, CARD):
            bal = finals[acc]
            for k in range(days_ago):
                flow = by_day.get((acc, (as_of - timedelta(days=k)).isoformat()), 0)
                bal = bal - flow if acc == CARD else bal + flow
            if acc == CARD:
                conn.execute("INSERT INTO balances VALUES(?,?,?,?,?,?)", (acc, f, bal, 500000 - bal - (pending_out[acc] if days_ago == 0 else 0), 500000, "USD"))
            else:
                conn.execute("INSERT INTO balances VALUES(?,?,?,?,?,?)", (acc, f, bal, bal - (pending_out[acc] if days_ago == 0 else 0), None, "USD"))
        conn.execute("INSERT INTO sync_runs(item_id, started_at, finished_at, ok, added, modified, removed, error_code) VALUES(?,?,?,?,?,?,?,?)",
                     (ITEM, f, f, 1, 12, 1, 0, None))
    conn.commit()
    counts = {"transactions": len(txns), "accounts": 3, "payday_anchor": paydays[-1].isoformat()}
    conn.close()
    os.chmod(path, 0o600)
    return counts


def add_charge(path: Path, txn_id: str, day: date, dollars: float, name: str, merchant: str | None, primary: str, detailed: str,
               account: str = CHK, pending: int = 0, pending_id: str | None = None, stamp: str | None = None) -> None:
    _refuse_unless_fixture(Path(path), "items", ITEM)
    conn = sqlite3.connect(path)
    stamp = stamp or datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc).isoformat()
    if pending_id:
        conn.execute("DELETE FROM transactions WHERE transaction_id=?", (pending_id,))
    conn.execute("INSERT INTO transactions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (txn_id, account, ITEM, day.isoformat(), day.isoformat(), int(round(dollars * 100)), "USD", name, merchant, pending,
                  pending_id, primary, detailed, "in store", stamp))
    conn.commit()
    conn.close()


BILLS_LIST = """# day | label | amount | note  (synthetic; mirrors the shape of a scratch note: some dates and amounts are off on purpose)
1 | Rent Riverbend | 1550
2 | Notewise | 20
3 | Trash Greenbin | ~11
7 | Pagewise books | 3
9 | Bike share Pedalco | ~6
13 | Internet Fiberline | 69.99
21 | Electricity Sunshine | ~130
22 | Shield car insurance | 142.30
24 | Cellwave phone | 85
24 | Water city | ~156
26 | Streamflix | 15.99 | autopay
28 | Renters insurance | 18 | paid by card
"""
PAYDAYS = {"cadence": "biweekly", "source": "calendar"}

if __name__ == "__main__":
    import sys
    print(build(Path(sys.argv[1])))


FAKE_CALLS = {
    "notewise": ("subscriptions.tech.ai", 0.95, "AI assistant subscription", "subscription"),
    "greenbin waste": ("utilities", 0.9, "trash pickup", "bill"),
    "pagewise": ("subscriptions.other", 0.85, "book club", "subscription"),
    "pedalco bike share": ("transport", 0.85, "bike share membership", "subscription"),
    "streamflix": ("subscriptions.media.streaming", 0.95, "video streaming", "subscription"),
    "tunebox": ("subscriptions.media.music", 0.95, "music streaming", "subscription"),
    "primeshow": ("subscriptions.media.streaming", 0.9, "video streaming", "subscription"),
    "cloudlocker": ("subscriptions.tech.cloud", 0.7, "cloud storage", "subscription"),
    "newsly": ("subscriptions.other", 0.8, "news subscription", "subscription"),
    "fitloop": ("subscriptions.other", 0.9, "gym membership", "subscription"),
    "riverbend apartments": ("rent", 0.98, "rent", "bill"),
    "sunshine power": ("utilities.electric", 0.97, "electric bill", "bill"),
    "city water utility": ("utilities.water", 0.96, "water bill", "bill"),
    "fiberline": ("utilities.internet", 0.96, "internet", "bill"),
    "cellwave wireless": ("utilities.phone", 0.96, "mobile phone", "bill"),
    "shield auto insurance": ("insurance.car", 0.97, "car insurance", "bill"),
    "drivewell auto finance": ("debt.loan", 0.95, "car loan payment", "debt"),
    "freshmart": ("groceries", 0.95, "groceries", "spend"),
    "costbox": ("groceries", 0.75, "warehouse club: groceries and household", "spend"),
    "fuelstop": ("transport.gas", 0.95, "gas", "spend"),
    "pharmaplus": ("health.pharmacy", 0.9, "pharmacy", "spend"),
    "taco orbit": ("dining.fast_food", 0.9, "fast food", "spend"),
    "burger barn": ("dining.fast_food", 0.9, "fast food", "spend"),
    "cafe luna": ("dining.coffee", 0.7, "cafe: coffee or lunch", "spend"),
    "sushi go": ("dining.restaurants", 0.9, "restaurant", "spend"),
    "pizza planet": ("dining.delivery", 0.85, "food delivery", "spend"),
    "bean there": ("dining.coffee", 0.95, "coffee", "spend"),
    "dripworks": ("dining.coffee", 0.95, "coffee", "spend"),
    "megamart": ("shopping.online", 0.8, "online marketplace", "spend"),
    "zappy": ("shopping.clothing", 0.85, "shoes", "spend"),
    "homebase depot": ("shopping.home", 0.85, "home improvement", "spend"),
    "partshive": ("tech.hardware", 0.9, "electronics parts", "spend"),
    "voltforge": ("tech.hardware", 0.92, "computer parts", "spend"),
    "promptly": ("subscriptions.tech.software", 0.9, "AI writing tool", "subscription"),
    "promptly payout": ("income.other", 0.95, "creator payout", "income"),
    "cineplex": ("fun.events", 0.9, "movies", "spend"),
    "steamy games": ("fun.games", 0.95, "video games", "spend"),
    "bowl o rama": ("fun.events", 0.9, "bowling", "spend"),
    "quickcuts": ("personal.hair", 0.95, "haircut", "spend"),
    "cashbridge": ("transfer.advance", 0.9, "pay advance and repayment", "transfer"),
    "zelle payment to sam q": ("transfer.p2p", 0.4, "payment to a person: rent share or a loan?", "transfer"),
    "acme logistics payroll": ("income.pay", 0.98, "paycheck", "income"),
    "transfer to savings account": ("transfer.own", 0.98, "to savings", "transfer"),
    "transfer from checking": ("transfer.own", 0.98, "from checking", "transfer"),
    "visa signature payment": ("transfer.card_payment", 0.98, "card payment", "transfer"),
    "payment thank you": ("transfer.card_payment", 0.98, "paying off the card", "transfer"),
    "purchase interest charge": ("fees.interest", 0.98, "card interest", "spend"),
    "overdraft fee": ("fees.bank", 0.98, "overdraft fee", "spend"),
    "foreign transaction fee": ("fees.foreign", 0.98, "foreign transaction fee", "spend"),
}


def fake_classifier(clusters: list[dict]) -> list[dict]:
    items = []
    for c in clusters:
        k = c["key"]
        base = k[:-3] if k.endswith("|in") else k
        cat, conf, what, kind = FAKE_CALLS.get(base, ("other", 0.3, "unknown merchant", "spend"))
        items.append({"key": k, "category": cat, "confidence": conf, "what": what, "reason": "fixture", "kind": kind})
    return items


def seed_hub(hub, payday_anchor: str) -> dict:
    import json
    from . import bills, classify, hubdb
    for r in bills.parse_list(BILLS_LIST):
        hub.add_bill({**r, "source": "list"})
    hubdb.set_setting(hub.hub, "paydays", json.dumps({"cadence": "biweekly", "anchor": payday_anchor, "source": "calendar"}))
    hub._bump()
    counts = classify.run_full(hub.hub, hub.data()["txns"], classifier=fake_classifier, log=lambda *_: None)
    hub._bump()
    return counts


RECEIPTS_DEMO = [
    ("matched", "walmart", 3, "decoded", [("BANANAS", 124, "groceries", "seed", "plain", 0), ("GV MILK 1GAL", 348, "groceries", "name", "rule", 0),
                                          ("BOUNTY TOWELS 6PK", 1297, "household", "seed", "plain", 91), ("HDMI CABLE 6FT", 988, "tech.hardware", "line", "rule", 69)],
     [("rcpt_demo_walmart", 3, 0)]),
    ("asked", "target", 4, "decoded", [("PAPER PLATES 50CT", 499, "household", "seed", "plain", 35), ("SHAMPOO 12OZ", 649, "personal", "store_default", "plain", 45)],
     [("rcpt_demo_target_a", 4, 0), ("rcpt_demo_target_b", 3, 0)]),
    ("pending", "freshmart", 1, "decoded", [("LARGE EGGS 12CT", 329, "groceries", "seed", "plain", 0), ("WHEAT BREAD", 299, "groceries", "seed", "plain", 0)],
     [("rcpt_demo_freshmart_p", 1, 1)]),
    ("waiting", "costco", 2, "decoded", [("KS PAPER TOWEL 12", 2199, "shopping", "store_default", "unconfirmed", 154),
                                         ("ROTISSERIE CHICKEN", 499, "groceries", "seed", "plain", 0),
                                         ("AA BATTERIES 40CT", 1599, "shopping", "store_default", "unconfirmed", 112)], []),
    ("needs_look", "walmart", 5, "needs_look", [("GV BUTTER", 412, None, None, "unconfirmed", 0), ("DISH SOAP", 287, None, None, "unconfirmed", 0)], []),
    ("amount", "carerx", 6, "asked", [("VITAMIN D3", 1099, "health.pharmacy", "seed", "plain", 77)], [("rcpt_demo_carerx", 5, 0)]),
    ("twin_lost", "kroger", 8, "asked", [("APPLES 3LB", 449, "groceries", "seed", "plain", 0)], []),
    ("unmatched", "greenleaf", 12, "unmatched", [("OAT MILK", 379, "groceries", "seed", "plain", 0)], []),
]


def seed_receipts(hub, money_db: Path, as_of: date, photo: bytes | None = None) -> dict:
    import hashlib
    import json
    from . import hubdb
    from .receipts import match, store as rstore
    _refuse_unless_fixture(Path(money_db), "items", ITEM)
    sha = hashlib.sha256(photo).hexdigest() if photo else None
    if photo:
        d = rstore.photos_dir(hub.cfg.data_dir)
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        (d / f"{sha}.jpg").write_bytes(photo)
    conn, ids = hub.hub, {}
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def receipt(key, store, days, status, lines, shots=1, checks=None):
        day = (as_of - timedelta(days=days)).isoformat()
        sub = sum(c for _, c, *_ in lines)
        tax = sum(ln[5] for ln in lines)
        stamp = (now - timedelta(days=days)).isoformat()
        rid = conn.execute("INSERT INTO receipts(created_at, updated_at, status, source, store, purchased_at, subtotal_cents, tax_cents, total_cents, "
                           "item_count, identity_key, checks, decoded_at, engine) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (stamp, stamp, status, "camera", store, f"{day}T10:15", sub, tax, sub + tax, len(lines), f"demo|{key}",
                            json.dumps(checks or {}), stamp, "both")).lastrowid
        for k, (desc, cents, cat, src, conf, tx) in enumerate(lines, 1):
            conn.execute("INSERT INTO receipt_items(receipt_id, line, raw_text, description, qty, line_cents, discount_cents, tax_cents, category, cat_source, "
                         "confidence) VALUES(?,?,?,?,?,?,?,?,?,?,?)", (rid, k, desc, desc, 1, cents, 0, tx, cat, src, conf))
        for seq in range(1, shots + 1):
            conn.execute("INSERT INTO receipt_files(receipt_id, seq, raw_sha256, sha256, mime, bytes, created_at, stripped_at) VALUES(?,?,?,?,?,?,?,?)",
                         (rid, seq, "0" * 64, sha, "image/jpeg", len(photo or b""), stamp, stamp if sha else None))
        ids[key] = rid
        return rid, day, sub + tax

    with hub.lock:
        for key, store, days, status, lines, charges in RECEIPTS_DEMO:
            checks = {"checks": {"items_subtotal": status != "needs_look", "subtotal_tax_total": True, "tax_rates": True, "items_sold": None,
                                 "tenders": True, "upc": None}}
            if status == "needs_look":
                checks["reason"] = "the items don't add up to the subtotal"
            rid, day, total = receipt(key, store, days, status, lines, shots=2 if key == "matched" else 1, checks=checks)
            for tid, cdays, pending in charges:
                cents = total + (100 if key == "amount" else 0)
                add_charge(money_db, tid, as_of - timedelta(days=cdays), cents / 100, store.upper() + " #0042", store.title(),
                           "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES", pending=pending)
            if key == "amount":
                conn.execute("UPDATE receipts SET checks=? WHERE id=?", (json.dumps({**checks, "match": {"by": "user", "reason": "amount"}}), rid))
                conn.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, created_at, updated_at) VALUES(?,?,?,?,?)",
                             (rid, charges[0][0], "asked", now.isoformat(), now.isoformat()))
            if key == "twin_lost":
                snap = {"account_id": CHK, "amount_cents": total, "date": day, "merchant_key": store}
                conn.execute("UPDATE receipts SET checks=? WHERE id=?", (json.dumps({**checks, "match": {"reason": "twin_lost", "pending": snap}}), rid))
        stamp = (now - timedelta(minutes=10)).isoformat()
        rid = conn.execute("INSERT INTO receipts(created_at, updated_at, status, source, session_id) VALUES(?,?,?,?,?)",
                           (stamp, stamp, "received", "camera", "demo-session")).lastrowid
        conn.execute("INSERT INTO receipt_files(receipt_id, seq, raw_sha256, mime, bytes, created_at) VALUES(?,?,?,?,?,?)",
                     (rid, 1, "0" * 64, "image/jpeg", 2048, stamp))
        ids["reading"] = rid
        dup, _, _ = receipt("duplicate", "walmart", 3, "duplicate", RECEIPTS_DEMO[0][4])
        conn.execute("UPDATE receipts SET duplicate_of=?, identity_key=NULL WHERE id=?", (ids["matched"], dup))
        hub._bump()
    c = rstore.open_store(hub.cfg.hub_db)
    try:
        match.run_job(c, money_db)
    finally:
        c.close()
    hub._bump()
    return ids

IMPORT_ACCOUNT = "acc_statement_synthetic"
IMPORT_BANK = "Synthetic Bank"
IMPORT_STATEMENT = [
    ("2030-06-02", "Bean Cafe", "-4.25", "imp-1"),
    ("2030-06-05", "Payroll", "1500.00", "imp-2"),
    ("2030-06-10", "Rent", "-1200.00", "imp-3"),
]


def write_csv(path: Path) -> Path:
    lines = ["Date,Description,Amount,Reference"] + [",".join(row) for row in IMPORT_STATEMENT]
    Path(path).write_text("\n".join(lines) + "\n")
    return Path(path)


def _ofx() -> str:
    rows = "".join(
        f"<STMTTRN><TRNTYPE>{'DEBIT' if row[2].startswith('-') else 'CREDIT'}"
        f"<DTPOSTED>{row[0].replace('-', '')}<TRNAMT>{row[2]}<FITID>{row[3]}<NAME>{row[1]}</STMTTRN>\n"
        for row in IMPORT_STATEMENT)
    return (
        "OFXHEADER:100\nDATA:OFXSGML\nVERSION:102\nSECURITY:NONE\nENCODING:USASCII\n\n"
        "<OFX><SIGNONMSGSRSV1><SONRS><STATUS><CODE>0<SEVERITY>INFO</STATUS>"
        f"<FI><ORG>{IMPORT_BANK}<FID>999</FI></SONRS></SIGNONMSGSRSV1>"
        "<BANKMSGSRSV1><STMTTRNRS><TRNUID>1<STATUS><CODE>0<SEVERITY>INFO</STATUS><STMTRS><CURDEF>USD"
        f"<BANKACCTFROM><BANKID>999000001<ACCTID>{IMPORT_ACCOUNT}<ACCTTYPE>CHECKING</BANKACCTFROM>"
        "<BANKTRANLIST><DTSTART>20300601<DTEND>20300630\n"
        f"{rows}</BANKTRANLIST><LEDGERBAL><BALAMT>1200.00<DTASOF>20300630</LEDGERBAL></STMTRS>"
        "</STMTTRNRS></BANKMSGSRSV1></OFX>\n")


def write_ofx(path: Path) -> Path:
    Path(path).write_text(_ofx())
    return Path(path)


def write_qfx(path: Path) -> Path:
    Path(path).write_text(_ofx().replace("<BANKACCTFROM>", "<INTU.BID>3000<BANKACCTFROM>", 1))
    return Path(path)
