from __future__ import annotations

import functools
import json
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from .taxonomy import OUTFLOW_ROLES, Taxonomy



def plaid_category(primary: str | None, detailed: str | None, tax: Taxonomy | None = None) -> str:
    return (tax or Taxonomy.default()).leaf_for_plaid(primary, detailed)


_NOISE = re.compile(r"\b(pos|debit|credit|card|purchase|ach|pmt|autopay|billpay|dir dep|web|tst|sq|dd|ppd|ccd|des|id|online|recurring|xfer|pending|www|com)\b", re.I)
_STORE_NO = re.compile(r"[#*]\s*\w+|\+?\b\d{3,}\b|\b[A-Z]{2}\s*\d{5}\b")
_DATES = re.compile(r"\b\d{1,2}/\d{1,2}(/\d{2,4})?\b")
_MULTI = re.compile(r"[\s\-_.,]+")
_SMALL = {"and", "of", "the", "to", "from", "for", "at", "a", "an", "in", "on", "by"}
_STATES = set("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT "
              "VT VA WA WV WI WY".split())
_SORT_DROP = re.compile(r"['\u2019&]")
_SORT_SEP = re.compile(r"[^a-z0-9]+")


def sort_words(text: str) -> list[str]:
    return _SORT_SEP.sub(" ", _SORT_DROP.sub("", text.lower())).split()


@functools.cache
def _sort_table() -> tuple[dict[str, tuple[int, str, str | None]], int]:
    data = json.loads(Path(__file__).with_name("builtin_sort.json").read_text())
    table: dict[str, tuple[int, str, str | None]] = {}
    for g in data["groups"]:
        for name, phrases in [*g.get("merchants", {}).items(), (None, g.get("keywords", []))]:
            for p in phrases:
                table.setdefault(p, (len(table), g["category"], name))
    return table, max(len(p.split()) for p in table)


@functools.lru_cache(maxsize=8192)
def builtin_match(text: str | None) -> tuple[str, str | None] | None:
    table, longest = _sort_table()
    words = sort_words(text or "")
    for n in range(min(longest, len(words)), 0, -1):
        hits = [table[p] for p in (" ".join(words[i:i + n]) for i in range(len(words) - n + 1)) if p in table]
        if hits:
            return min(hits)[1:]
    return None


def builtin_category(name: str | None, merchant_name: str | None, inflow: bool, tax: Taxonomy | None = None) -> str | None:
    tax = tax or Taxonomy.default()
    hit = builtin_match(f"{name or ''} {merchant_name or ''}")
    cat = tax.normalise(hit[0]) if hit else "other"
    if cat == "other" or (inflow and tax.role(cat) != "transfer"):
        return None
    return cat


def clean_merchant(name: str | None, merchant_name: str | None) -> str:
    if merchant_name and merchant_name.strip():
        return merchant_name.strip()
    hit = builtin_match(name)
    if hit and hit[1]:
        return hit[1]
    s = name or ""
    s = s.split("*", 1)[1] if "*" in s and len(s.split("*", 1)[1]) > 3 else s
    s = _DATES.sub(" ", s)
    s = _STORE_NO.sub(" ", s)
    s = _NOISE.sub(" ", s)
    s = _MULTI.sub(" ", s).strip()
    if not s:
        s = (name or "").strip()
    words = s.split(" ")
    if len(words) > 1 and words[-1] in _STATES:
        words.pop()
    out = []
    for i, w in enumerate(words):
        lw = w.lower()
        if i and lw in _SMALL:
            out.append(lw)
        else:
            out.append(w[:1].upper() + w[1:].lower())
    return " ".join(out)[:48]


def merchant_key(name: str | None, merchant_name: str | None) -> str:
    base = (merchant_name or clean_merchant(name, None)).lower()
    return _MULTI.sub(" ", re.sub(r"[^a-z0-9 ]", " ", base)).strip()[:48]


CONFIDENCE_BAR = 0.8


def rule_key(key: str, inflow: bool) -> str:
    return f"{key}|in" if inflow else key


def _is_model(row: dict | None) -> bool:
    return bool(row) and row.get("source") == "model" and not row.get("confirmed")


def _conf(row: dict) -> float:
    c = row.get("confidence")
    try:
        c = float(c)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if c != c else c


def _other_direction(inflow: bool, sorted_as: str, answer: str, tax: Taxonomy) -> bool:
    """An answer about money out doesn't file money in that sorts as income or a transfer under spending, and an
    answer about income doesn't file a purchase as income. A refund still follows its purchase."""
    role, to = tax.role(sorted_as), tax.role(answer)
    return role not in OUTFLOW_ROLES and to in OUTFLOW_ROLES if inflow else role in OUTFLOW_ROLES and to == "income"


def rule_matches(r: dict, t: dict) -> bool:
    pat = (r.get("pattern") or "").lower()
    if not pat:
        return False
    field = r.get("field") or "any"
    if field == "any":
        target = f"{t.get('name') or ''} {t.get('merchant_name') or ''}"
    else:
        target = (t.get("name") if field == "name" else t.get("merchant_name")) or ""
    return pat in target.lower()


def apply_overlays(txns: list[dict], merchants: dict[str, dict], overrides: dict[str, dict], rules: list[dict],
                   tax: Taxonomy | None = None, receipt_cats: dict[str, str] | None = None) -> list[dict]:
    tax = tax or Taxonomy.default()
    posted = {(t["account_id"], t["pending_transaction_id"]): t["transaction_id"] for t in txns
              if not t.get("pending") and t.get("pending_transaction_id")}
    out = []
    sides = {(merchant_key(t.get("name"), t.get("merchant_name")), t["amount_cents"] > 0) for t in txns}
    for t in txns:
        key = merchant_key(t.get("name"), t.get("merchant_name"))
        label = clean_merchant(t.get("name"), t.get("merchant_name"))
        cat = tax.normalise(tax.leaf_for_plaid(t.get("category_primary"), t.get("category_detailed")))
        src = "plaid"
        confirmed = False
        # A named merchant on the built-in list beats Plaid's catch-all codes (GENERAL_SERVICES_OTHER_GENERAL_SERVICES and the like).
        vague = cat == "other" or "_OTHER_" in (t.get("category_detailed") or "")
        hit = builtin_match(f"{t.get('name') or ''} {t.get('merchant_name') or ''}") if vague else None
        guess = builtin_category(t.get("name"), t.get("merchant_name"), t["amount_cents"] > 0, tax) if cat == "other" or (hit and hit[1]) else None
        if guess:
            cat, src = guess, "builtin"
        if t.get("entry_category"):
            cat, src, confirmed = tax.normalise(t["entry_category"]), "entry", bool(t.get("entry_confirmed"))
        m = merchants.get(key)
        inflow = t["amount_cents"] > 0
        m_in = merchants.get(f"{key}|in") if inflow else None

        def applies(row):  # where money only ever moves one way, the answer can only be about that
            return row is m_in or (key, not inflow) not in sides or not _other_direction(inflow, cat, tax.normalise(row["category"]), tax)
        for row in (m, m_in):
            if _is_model(row) and row.get("category") and applies(row):
                cat, src, confirmed = tax.normalise(row["category"]), "model", _conf(row) >= CONFIDENCE_BAR
        for r in rules:
            if rule_matches(r, t):
                if r.get("category"):
                    cat, src, confirmed = tax.normalise(r["category"]), "rule", True
                if r.get("label"):
                    label = r["label"]
        for row in (m, m_in):
            if not row:
                continue
            if row.get("label"):
                label = row["label"]
            if row.get("category") and not _is_model(row) and applies(row):
                cat, src, confirmed = tax.normalise(row["category"]), "merchant", True
        rc = (receipt_cats or {}).get(t["transaction_id"])
        if rc:
            cat, src, confirmed = tax.normalise(rc), "receipt", True
        o = overrides.get(t["transaction_id"])
        note = None
        if o:
            if o.get("category"):
                cat, src, confirmed = tax.normalise(o["category"]), "edit", True
            if o.get("merchant_label"):
                label = o["merchant_label"]
            note = o.get("note")
        e = dict(t)
        e.update({"merchant": label, "merchant_key": key, "category": cat, "category_source": src, "note": note,
                  "confirmed": confirmed, "role": tax.role(cat)})
        if t.get("pending") and (t["account_id"], t["transaction_id"]) in posted:  # the posted charge counts instead
            e.update(role="superseded", superseded_by=posted[(t["account_id"], t["transaction_id"])])
        out.append(e)
    return out


def split_id(tid: str, part: int) -> str:
    return f"{tid}~{part}"


def posted_holds(txns: list[dict]) -> dict[str, str]:
    """Each hold and the one charge the bank posted for it. What a person did to the hold counts for that charge."""
    out: dict[str, set] = defaultdict(set)
    for t in txns:
        if not t.get("pending") and t.get("pending_transaction_id"):
            out[t["pending_transaction_id"]].add(t.get("split_of") or t["transaction_id"])
    return {hold: next(iter(ids)) for hold, ids in out.items() if len(ids) == 1}


def apply_splits(txns: list[dict], splits: dict[str, list[dict]], tax: Taxonomy | None = None, overrides: dict[str, dict] | None = None) -> list[dict]:
    """`overrides`: an answer given on the posted charge itself is newer than a split of its hold, and wins."""
    tax = tax or Taxonomy.default()
    if not splits:
        return txns
    live = {t["transaction_id"] for t in txns if t.get("pending") and not t.get("superseded_by")}
    from_hold = {tid: splits[hold] for hold, tid in posted_holds(txns).items()
                 if hold in splits and hold not in live and not ((overrides or {}).get(tid) or {}).get("category") and not any(p.get("source") == "receipt" for p in splits[hold])}
    out = []
    for t in txns:
        parts = splits.get(t["transaction_id"]) or from_hold.get(t["transaction_id"])
        # Parts are stored as the charge's own direction, so a refund or coupon part is below zero.
        total = sum(int(p["amount_cents"]) for p in parts or [])
        if not parts or len(parts) < 2 or abs(total) != abs(t["amount_cents"]):
            out.append(t)
            continue
        sign = 1 if (t["amount_cents"] < 0) == (total < 0) else -1
        for p in sorted(parts, key=lambda p: p["part"]):
            cat = tax.normalise(p["category"])
            e = dict(t)
            e.update({"transaction_id": split_id(t["transaction_id"], p["part"]), "split_of": t["transaction_id"], "split_part": p["part"],
                      "split_total_cents": t["amount_cents"], "amount_cents": sign * int(p["amount_cents"]), "category": cat,
                      "category_source": "split", "confirmed": True, "role": "superseded" if t.get("superseded_by") else tax.role(cat), "receipt_id": p.get("receipt_id")})
            out.append(e)
    return out


def merge_splits(txns: list[dict]) -> list[dict]:
    if not any(t.get("split_of") for t in txns):
        return txns
    out, groups = [], {}
    for t in txns:
        sid = t.get("split_of")
        if not sid:
            out.append(t)
            continue
        g = groups.get(sid)
        if g is None:
            g = groups[sid] = dict(t, transaction_id=sid, amount_cents=0, _big=0)
            g.pop("split_of", None)
            out.append(g)
        g["amount_cents"] += t["amount_cents"]
        if abs(t["amount_cents"]) > g["_big"]:
            g.update({"_big": abs(t["amount_cents"]), "category": t["category"], "role": t.get("role")})
    for g in groups.values():
        g.pop("_big", None)
    return out


CADENCES = [
    ("weekly", 7, 2), ("biweekly", 14, 3), ("monthly", 30, 5), ("quarterly", 91, 10), ("yearly", 365, 20),
]
SUBSCRIPTION_ROLES = {"subscription", "discretionary"}
BILL_ROLES = {"fixed"}
BILL_LIKE_ROLES = ("fixed", "subscription", "debt")
FLEX_ROLES = ("essential", "discretionary", "fees", "unsorted")
ONE_OFF_FLOOR_CENTS = 20000  # a single flexible charge this size, or a fifth of a typical month's flexible spending if more, is a one-off
SILENT_STATUSES = ("notbill", "cancelled")


def counts_as_due(r: dict) -> bool:
    if r.get("ended"):
        return False
    if r.get("status") == "cancelled" and r.get("charged_after_cancel"):
        return True
    return r.get("status") not in SILENT_STATUSES


def is_subscription(r: dict) -> bool:
    return r.get("kind") == "subscription"


def _parse(d: str) -> date:
    return date.fromisoformat(d[:10])


def _add_months(d: date, n: int) -> date:
    y, m = d.year, d.month + n
    while m > 12:
        m -= 12
        y += 1
    while m < 1:
        m += 12
        y -= 1
    last = (date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)) - timedelta(days=1)
    return date(y, m, min(d.day, last.day))


def step(d: date, cadence: str) -> date:
    if cadence == "weekly":
        return d + timedelta(days=7)
    if cadence == "biweekly":
        return d + timedelta(days=14)
    return _add_months(d, {"monthly": 1, "quarterly": 3, "yearly": 12}[cadence])


def _cadence(intervals: list[int]) -> tuple[str, int] | None:
    if not intervals:
        return None
    med = statistics.median(intervals)
    for name, nominal, tol in CADENCES:
        if abs(med - nominal) <= tol:
            hits = sum(1 for i in intervals if abs(i - nominal) <= tol + 2)
            if hits >= max(2, 0.6 * len(intervals)):
                return name, nominal
    return None


_DEFAULT_TAX: Taxonomy | None = None


def role_of(t: dict, tax: Taxonomy | None = None) -> str:
    r = t.get("role")
    if r:
        return r
    global _DEFAULT_TAX
    if tax is None:
        if _DEFAULT_TAX is None:
            _DEFAULT_TAX = Taxonomy.default()
        tax = _DEFAULT_TAX
    return tax.role(t.get("category") or "other")


BAND_ROLES = ("subscription",)


def _bands(items: list[dict]) -> list[list[dict]]:
    out: list[list[dict]] = []
    for t in sorted(items, key=lambda x: abs(x["amount_cents"])):
        a = abs(t["amount_cents"])
        if out and a <= abs(out[-1][-1]["amount_cents"]) * 1.12 + 100:
            out[-1].append(t)
        else:
            out.append([t])
    return [sorted(b, key=lambda x: x["date"]) for b in out]


def _uniq_dates(items: list[dict]) -> list[date]:
    uniq: list[date] = []
    for d in sorted(_parse(x["date"]) for x in items):
        if not uniq or (d - uniq[-1]).days > 2:
            uniq.append(d)
    return uniq


def _series(key: str, inflow: bool, items: list[dict], pend: list[date], as_of: date, min_occ: int, band: bool = False) -> dict | None:
    items = sorted(items, key=lambda x: x["date"])
    uniq = _uniq_dates(items)
    if len(items) < min_occ or len(uniq) < min_occ:
        return None
    intervals = [(b - a).days for a, b in zip(uniq, uniq[1:])]
    cad = _cadence(intervals[-8:])
    if not cad:
        return None
    name, nominal = cad
    tol = next(t for n, _, t in CADENCES if n == name)
    amounts = [abs(x["amount_cents"]) for x in items[-8:]]
    typical = int(statistics.median(amounts))
    spread = max(amounts) - min(amounts)
    variable = spread > max(1000, 0.2 * typical)
    cat = items[-1]["category"]
    role = role_of(items[-1])
    if variable and spread > max(5000, 0.6 * typical) and role not in BILL_ROLES:
        return None
    last = uniq[-1]
    active = (as_of - last).days <= nominal * 1.5 + 7
    nxt = step(last, name)
    if inflow:
        while nxt < as_of and active:
            nxt = step(nxt, name)
        late = False
    else:
        payments, edge = _payments(items, typical), as_of - timedelta(days=tol)
        nxt, first = next_unpaid(payments, name, edge) if active else (nxt, nxt)
        if_paid = {pd.isoformat(): next_unpaid([*payments, pd], name, edge) for pd in pend if active and (pd - payments[-1]).days > 2}
        late = active and nxt < as_of
    usual = usual_day(uniq, name)
    if inflow:
        if cat == "transfer.card_payment":
            return None
        kind = "income"
    elif role == "debt" or cat == "transfer.card_payment":
        kind = "debt_payment"
    elif role in BILL_ROLES or typical >= 20000:
        kind = "bill"
    elif role in SUBSCRIPTION_ROLES and name in ("monthly", "yearly") and typical < 10000 and not variable:
        kind = "subscription"
    elif role == "discretionary":
        kind = "other"
    else:
        kind = "bill" if name in ("monthly", "quarterly", "yearly") else "other"
    if kind == "other":
        return None
    merchant = items[-1]["merchant"]
    return {
        "series_key": f"{key}|{'in' if inflow else 'out'}" + (f"@{round(typical / 100)}" if band else ""),
        "merchant": f"{merchant} ({_fmt(typical)} plan)" if band else merchant,
        "merchant_key": key,
        "category": cat,
        "role": role,
        "kind": kind,
        "cadence": name,
        "typical_cents": typical,
        "variable": variable,
        "first_seen": uniq[0].isoformat(),
        "last_seen": last.isoformat(),
        "next_expected": nxt.isoformat() if active else None,
        "late": late,
        "occurrences": len(uniq),
        "active": active,
        "account_id": items[-1]["account_id"],
        "yearly_cents": typical * {"weekly": 52, "biweekly": 26, "monthly": 12, "quarterly": 4, "yearly": 1}[name],
        "price_change": price_change(items),
        "due_day": int(statistics.median(d.day for d in uniq[-6:])) if name in ("monthly", "quarterly", "yearly") else None,
        "weekday": uniq[-1].weekday() if name in ("weekly", "biweekly") else None,
        "band": band,
        **({"due_day": usual} if usual else {}),
        **({"unpaid_since": (first - timedelta(days=tol)).isoformat()} if not inflow and first < nxt else {}),
        **({"if_paid": if_paid} if not inflow and if_paid else {}),
    }


def detect_recurring(txns: list[dict], as_of: date, min_occ: int = 3) -> list[dict]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    pending: dict[tuple, list[date]] = defaultdict(list)
    for t in merge_splits(txns):
        if role_of(t) == "fees" or (role_of(t) == "transfer" and t.get("category") != "transfer.card_payment"):
            continue
        gkey = (t["merchant_key"], t["amount_cents"] > 0)
        if t.get("pending"):
            pending[gkey].append(_parse(t["date"]))
            continue
        groups[gkey].append(t)
    series = []
    for (key, inflow), items in groups.items():
        whole = _series(key, inflow, items, pending[(key, inflow)], as_of, min_occ)
        if not inflow and role_of(max(items, key=lambda x: x["date"])) in BAND_ROLES:
            bands = [b for b in _bands(items) if len(_uniq_dates(b)) >= min_occ]
            if len(bands) >= 2 or (whole is None and bands):
                found = [s for s in (_series(key, inflow, b, pending[(key, inflow)], as_of, min_occ, band=True) for b in bands) if s]
                if len(found) == 1:
                    found[0].update(series_key=f"{key}|out", merchant=max(items, key=lambda x: x["date"])["merchant"], band=False)
                if found:
                    series.extend(found)
                    continue
        if whole:
            series.append(whole)
    _pay_pending(series, merge_splits([t for t in txns if t.get("pending")]), as_of)
    series.sort(key=lambda s: (not s["active"], s["next_expected"] or "9999", -s["typical_cents"]))
    return series


def month_of(d: str) -> str:
    return d[:7]


def prev_month(m: str) -> str:
    y, mo = int(m[:4]), int(m[5:7])
    return f"{y - 1}-12" if mo == 1 else f"{y}-{mo - 1:02d}"


def next_month(m: str) -> str:
    y, mo = int(m[:4]), int(m[5:7])
    return f"{y + 1}-01" if mo == 12 else f"{y}-{mo + 1:02d}"


def days_in_month(month: str) -> int:
    y, m = int(month[:4]), int(month[5:7])
    nxt = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
    return (nxt - date(y, m, 1)).days


UPCOMING = "upcoming"  # the role of a charge dated after today: the row stays on every list, no total counts it before its day
NOT_COUNTED = ("superseded", UPCOMING)  # and a pending row its posted charge replaced


def settle_days(raw: list[dict], typed, as_of: date) -> bool:
    """Money already spent counts today, though the bank dates it later: a pending row, one bought by today, and one
    that replaced a pending or a typed row (`typed`). True when a row got another day."""
    today, moved = as_of.isoformat(), False
    for t in raw:
        if t["date"][:10] > today and (t.get("pending") or t.get("pending_transaction_id") or t["transaction_id"] in typed
                                       or (t.get("authorized_date") or t["date"])[:10] <= today):
            t["date"], moved = today, True
    return moved


def mark_upcoming(txns: list[dict], as_of: date) -> None:
    today = as_of.isoformat()
    for t in txns:
        if t["date"][:10] > today and t.get("role") != "superseded":
            t["role"] = UPCOMING


def counting(txns: list[dict]) -> list[dict]:
    return [t for t in txns if t.get("role") not in NOT_COUNTED]


def is_spend(t: dict) -> bool:
    return role_of(t) in OUTFLOW_ROLES


def spent_by_category(txns: list[dict], month: str, tax: Taxonomy | None = None) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for t in txns:
        if month_of(t["date"]) != month or not is_spend(t):
            continue
        out[t["category"]] += -t["amount_cents"]
    return dict(out)


def rollup(leaf_totals: dict[str, int], tax: Taxonomy) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for nid, v in leaf_totals.items():
        for a in tax.ancestors(nid) or [nid]:
            out[a] += v
    return dict(out)


def month_range(txns: list[dict], as_of: date) -> list[str]:
    """The months from the first transaction to today, oldest first: at most the newest 120."""
    m = month_of(as_of.isoformat())
    first = min((month_of(t["date"]) for t in txns), default=m)
    out = [m]
    while first < m and len(out) < 120:
        m = prev_month(m)
        out.append(m)
    return out[::-1]


def true_spend(txns: list[dict], tax: Taxonomy, as_of: date, typical_months: int = 6) -> dict:
    months = month_range(txns, as_of)
    cur = month_of(as_of.isoformat())
    day, days = as_of.day, days_in_month(cur)
    leaf: dict[str, dict[str, int]] = {m: defaultdict(int) for m in months}
    leaf_to_day: dict[str, dict[str, int]] = {m: defaultdict(int) for m in months}
    counts: dict[str, dict[str, int]] = {m: defaultdict(int) for m in months}
    income: dict[str, int] = defaultdict(int)
    transfers: dict[str, int] = defaultdict(int)
    pending_cents: dict[str, int] = defaultdict(int)
    cur_charges: list[tuple[str, int]] = []
    older: dict[str, int] = defaultdict(int)  # spending before the first listed month: only in the all-time totals
    for t in txns:
        m = month_of(t["date"])
        role = role_of(t, tax)
        if m not in leaf:
            if m < months[0] and role not in ("income", "transfer") and is_spend(t):
                older[t["category"]] += -t["amount_cents"]
            continue
        if role == "income":
            income[m] += t["amount_cents"]
        elif role == "transfer":
            transfers[m] += t["amount_cents"]
        elif is_spend(t):
            leaf[m][t["category"]] += -t["amount_cents"]
            counts[m][t["category"]] += 1
            if int(t["date"][8:10]) <= day:
                leaf_to_day[m][t["category"]] += -t["amount_cents"]
            if t.get("pending"):
                pending_cents[m] += -t["amount_cents"]
            if m == cur and t["amount_cents"] < 0:
                cur_charges.append((t["category"], -t["amount_cents"]))
    by_month = {m: rollup(leaf[m], tax) for m in months}
    older = rollup(older, tax)
    count_by_month = {m: rollup(counts[m], tax) for m in months}
    full = [m for m in months if m < cur]
    last_full = full[-1] if full else None
    recent3 = full[-3:]
    cand = [m for m in full[-typical_months:] if sum(by_month[m].values())]
    n_rows = {m: sum(counts[m].values()) for m in cand}
    floor = 0.35 * statistics.median(n_rows.values()) if len(cand) >= 3 else 0
    thin = [m for m in cand if n_rows[m] < floor]
    typ_src = [m for m in cand if m not in thin]
    to_day = {m: rollup(leaf_to_day[m], tax) for m in typ_src}
    nodes = {}
    for nid in tax.walk():
        vals = [by_month[m].get(nid, 0) for m in typ_src]
        typical = int(statistics.median(vals)) if len(vals) >= 2 else None
        this = by_month[cur].get(nid, 0)
        avg3 = int(sum(by_month[m].get(nid, 0) for m in recent3) / len(recent3)) if recent3 else None
        nodes[nid] = {
            "id": nid, "label": tax.label(nid), "path": tax.path(nid), "role": tax.role(nid), "depth": tax.depth(nid),
            "parent_id": tax.nodes[nid].get("parent_id"),
            "this_month_cents": this, "this_month_count": count_by_month[cur].get(nid, 0),
            "last_full_cents": by_month[last_full].get(nid, 0) if last_full else None,
            "avg3_cents": avg3, "typical_cents": typical, "typical_months": len(vals),
            "typical_to_day_cents": int(statistics.median(to_day[m].get(nid, 0) for m in typ_src)) if len(vals) >= 2 and tax.role(nid) in FLEX_ROLES else None,
            "vs_typical_cents": (this - typical) if typical is not None else None,
            "all_time_cents": sum(by_month[m].get(nid, 0) for m in months) + older.get(nid, 0),
        }
    spend_total = sum(v for n, v in by_month[cur].items() if tax.depth(n) == 0 and tax.role(n) in OUTFLOW_ROLES)
    typ_total_vals = [sum(v for n, v in by_month[m].items() if tax.depth(n) == 0 and tax.role(n) in OUTFLOW_ROLES) for m in typ_src]
    typ_income = [income[m] for m in typ_src]
    # A single charge this big is a one-off: it counts once instead of being stretched across the month
    # (a $2,000 purchase on day 3 is not $20,000 of spending by month end).
    flex = [b for b in tax.buckets() if tax.role(b) in OUTFLOW_ROLES and tax.role(b) not in BILL_LIKE_ROLES]
    one_off_floor = max(ONE_OFF_FLOOR_CENTS, sum(nodes[b]["typical_cents"] or 0 for b in flex) // 5)
    one_leaf: dict[str, int] = defaultdict(int)
    one_n: dict[str, int] = defaultdict(int)
    for cat, c in cur_charges:
        if c >= one_off_floor:
            one_leaf[cat] += c
            one_n[cat] += 1
    one_by, one_count = rollup(one_leaf, tax), rollup(one_n, tax)
    fixed_part = flex_part = one_off_cents = one_off_n = 0
    for b in tax.buckets():
        role = tax.role(b)
        if role not in OUTFLOW_ROLES:
            continue
        this = by_month[cur].get(b, 0)
        if role in BILL_LIKE_ROLES:
            typ = nodes[b]["typical_cents"] or 0
            fixed_part += max(this, typ)
        else:
            one = min(one_by.get(b, 0), max(this, 0))
            flex_part += (int((this - one) * days / day) if day else 0) + one
            one_off_cents += one
            one_off_n += one_count.get(b, 0)
    one_off_basis = (f"; {one_off_n} charge{'s' if one_off_n > 1 else ''} of {_fmt(one_off_floor)} or more ({_fmt(one_off_cents)}) counted once, "
                     "not spread over the month" if one_off_n else f"; any single charge of {_fmt(one_off_floor)} or more counts once")
    return {
        "months": months, "current": cur, "last_full": last_full, "typical_from": typ_src, "thin_months": thin, "recent3": recent3,
        "by_month": {m: dict(by_month[m]) for m in months},
        "own_by_month": {m: dict(leaf[m]) for m in months},
        "income_by_month": {m: income.get(m, 0) for m in months},
        "transfers_by_month": {m: transfers.get(m, 0) for m in months},
        "pending_by_month": {m: pending_cents.get(m, 0) for m in months},
        "nodes": nodes,
        "totals": {
            "this_month_cents": spend_total, "day": day, "days": days,
            "projection_cents": fixed_part + flex_part if day else None,
            "projection_parts": {"bills_cents": fixed_part, "flexible_cents": flex_part},
            "typical_cents": int(statistics.median(typ_total_vals)) if len(typ_total_vals) >= 2 else None,
            "typical_income_cents": int(statistics.median(typ_income)) if len(typ_income) >= 2 else None,
            "last_full_cents": sum(v for n, v in by_month[last_full].items() if tax.depth(n) == 0 and tax.role(n) in OUTFLOW_ROLES) if last_full else None,
            "income_this_month_cents": income.get(cur, 0),
        },
        "basis": {
            "this_month": f"posted and pending charges dated {cur}, refunds netted, transfers excluded",
            "typical": (f"median of the last {len(typ_src)} full months with activity" + (f" ({', '.join(thin)} left out: too little data that month)" if thin else ""))
                       if len(typ_src) >= 2 else "not enough full months yet",
            "typical_to_day": f"median of what the last {len(typ_src)} full months had spent by day {day}" if len(typ_src) >= 2 else "not enough full months yet",
            "avg3": f"average of {len(recent3)} full months" if recent3 else "no full month yet",
            "projection": f"fixed bills, subscriptions and debt payments at their typical month (or what is already paid, if more) "
                          f"+ flexible spending so far ÷ {day} days × {days} days{one_off_basis}: an estimate",
        },
    }


def budget_for(budgets: list[dict], category: str, month: str) -> dict | None:
    best = None
    for b in budgets:
        if b["category"] == category and b["month_from"] <= month and (best is None or b["month_from"] > best["month_from"]):
            best = b
    return None if best and best.get("removed") else best


def plan_month(txns: list[dict], budgets: list[dict], month: str, tax: Taxonomy | None = None) -> dict:
    tax = tax or Taxonomy.default()
    first = min([month] + [b["month_from"] for b in budgets])
    changes = defaultdict(list)
    spending = defaultdict(lambda: defaultdict(int))
    for b in budgets:
        if b["month_from"] <= month:
            changes[b["month_from"]].append(b)
    for t in txns:
        m = month_of(t["date"])
        if first <= m <= month and is_spend(t):
            spending[m][t["category"]] -= t["amount_cents"]

    active, carry = {}, {}
    rows, overlaps = [], []
    unplanned_leaf: dict[str, int] = defaultdict(int)
    previous = None
    for m in sorted(changes.keys() | spending.keys() | {month}):
        # A single empty month fills each rolling budget to its cap.
        if previous and previous != prev_month(m):
            carry = {c: b["amount_cents"] for c, b in active.items() if b.get("rollover", 1)}
        previous = m
        for b in changes[m]:
            if b.get("removed"):
                active.pop(b["category"], None)
                carry.pop(b["category"], None)
            else:
                active[b["category"]] = b
        spent = defaultdict(int)
        for c, value in spending[m].items():
            path = tax.ancestors(c) or [c]
            match = next((a for a in reversed(path) if a in active), None)
            if match is not None:
                spent[match] += value
            elif m == month:
                unplanned_leaf[path[1] if len(path) > 1 else c] += value
        for c in sorted(active):
            b = active[c]
            planned = b["amount_cents"]
            ro = bool(b.get("rollover", 1))
            carried = carry.get(c, 0) if ro else 0
            left = planned + carried - spent[c]
            carry[c] = min(max(0, left), planned) if ro else 0
            if m == month:
                parent = next((a for a in reversed(tax.ancestors(c)) if a != c and a in active), None)
                if parent is not None:
                    overlaps.append({"parent": parent, "child": c})
                rows.append({"category": c, "label": tax.label(c), "path": tax.path(c), "role": tax.plan_role(c),
                             "planned_cents": planned, "carried_cents": carried, "spent_cents": spent[c],
                             "left_cents": left, "rollover": ro})
    unplanned = [{"category": c, "label": tax.label(c), "spent_cents": v}
                 for c, v in sorted(unplanned_leaf.items(), key=lambda kv: -kv[1]) if v > 0]
    planned = sum(r["planned_cents"] for r in rows)
    carried = sum(r["carried_cents"] for r in rows)
    spent = sum(r["spent_cents"] for r in rows)
    return {"month": month, "rows": rows, "unplanned": unplanned, "planned_cents": planned, "carried_cents": carried,
            "spent_cents": spent, "left_cents": planned + carried - spent,
            "spent_all_cents": sum(spending[month].values()), "overlaps": overlaps}


def suggest_budgets(txns: list[dict], as_of: date, tax: Taxonomy | None = None, months: int = 3) -> list[dict]:
    tax = tax or Taxonomy.default()
    m = month_of(as_of.isoformat())
    totals: dict[str, list[int]] = defaultdict(list)
    first = min((t["date"] for t in txns), default="")
    for _ in range(months):
        m = prev_month(m)
        # Only months the history covers: a first month that starts late counts only when it is all there is.
        if totals and (m < month_of(first) or m == month_of(first) and first[8:10] > "07"):
            break
        s = rollup(spent_by_category(txns, m, tax), tax)
        for c in tax.walk():
            if tax.depth(c) == 1 and tax.plan_role(c) in ("flex", "fixed"):
                totals[c].append(s.get(c, 0))
    out = []
    for c, vals in totals.items():
        avg = sum(vals) / len(vals) if vals else 0
        if avg <= 0:
            continue
        amount = int(-(-avg // 500) * 500)
        out.append({"category": c, "amount_cents": amount, "rollover": 1 if tax.plan_role(c) == "flex" else 0})
    out.sort(key=lambda b: -b["amount_cents"])
    return out


def daily_balances(current_cents: int, txns: list[dict], as_of: date, days: int = 90, credit: bool = False) -> list[tuple[str, int]]:
    sign = -1 if credit else 1
    by_day: dict[date, int] = defaultdict(int)
    for t in txns:
        if t.get("pending"):
            continue
        by_day[_parse(t["date"])] += t["amount_cents"]
    out = []
    bal = current_cents
    d = as_of
    for _ in range(days):
        out.append((d.isoformat(), bal))
        bal -= sign * by_day.get(d, 0)
        d -= timedelta(days=1)
    out.reverse()
    return out


def next_due(due_day: int, as_of: date) -> date:
    d = min(due_day, days_in_month(as_of.isoformat()[:7]))
    cand = as_of.replace(day=d)
    if cand < as_of:
        cand = _add_months(as_of.replace(day=1), 1)
        cand = cand.replace(day=min(due_day, days_in_month(cand.isoformat()[:7])))
    return cand


def on_day(d: date, day: int) -> date:
    """That day in d's month: the 31st of February is its last day."""
    return d.replace(day=min(day, days_in_month(d.isoformat()[:7])))


def due_near(d: date, day: int) -> date:
    first = d.replace(day=1)
    return min((on_day(_add_months(first, n), day) for n in (-1, 0, 1)), key=lambda x: abs((d - x).days))


def lands(d: date, due: date) -> bool:
    """A payment due that day posts that day or the next business day, or on the Friday before a weekend."""
    wd = due.weekday()
    return -max(0, wd - 4) <= (d - due).days <= (3 if wd == 4 else max(1, 8 - wd) if wd > 4 else 1)


def usual_day(dates: list[date], cadence: str, pay: bool = False) -> int | None:
    """The day of the month that at least two thirds of the latest dates are due on, so one late payment doesn't move it.
    Of two days that fit as well, a bill is due on the earlier and pay comes on the later: the money is held longer."""
    recent = dates[-6:]
    if cadence not in _STEP_MONTHS:
        return None

    def fit(day: int) -> tuple[int, ...]:
        dues = [(d, due_near(d, day)) for d in recent]
        off = [abs((d - due).days) for d, due in dues if (lands(d, due) if not pay or due.weekday() > 4 else d == due)]
        near = dues[-1][1].toordinal()
        return (len(off), near, day) if pay else (len(off), -sum(off), -near, -day)
    best = max({d.day for d in recent}, key=fit)
    return best if 3 * fit(best)[0] >= 2 * len(recent) else None


PAID_EARLY, PAID_LATE = 5, 10  # a payment this many days around a due date paid that one


def next_unpaid(dates: list[date], cadence: str, edge: date) -> tuple[date, date]:
    """The next due date on or after edge, and the first due date since the last payment.

    One step on from the last payment, or the usual day of the month. A last payment off that day was late, extra, or the first
    on a new day: the earlier date comes first and the other once it has passed, so the money is held either way."""
    last, day = dates[-1], usual_day(dates, cadence)
    ahead = [step(last, cadence)]

    def after(d: date) -> date:
        return on_day(step(d.replace(day=1), cadence), day) if day else step(d, cadence)

    def paid(d: date) -> date | None:
        due = due_near(d, day)
        return due if lands(d, due) or -PAID_EARLY <= (d - due).days <= PAID_LATE else None
    if day:
        due = paid(last)
        if due:
            ahead = [after(due)] if lands(last, due) else [after(due), *ahead]
        elif len(dates) > 1 and (before := paid(dates[-2])) and (after(before) - last).days > PAID_EARLY:
            ahead = [after(before), *ahead]  # extra: the next due date is still to be paid
        else:
            day = None
    nxt = min((d for d in ahead if d >= edge), default=ahead[0])
    while nxt < edge:
        nxt = after(nxt)
    return nxt, min(ahead)


RULE_FIELDS = ("amount", "cadence", "day", "paycheck", "category", "skip")
RULE_SCOPES = ("one", "forward")
_STEP_DAYS = {"weekly": 7, "biweekly": 14}
_STEP_MONTHS = {"monthly": 1, "quarterly": 3, "yearly": 12}
PROJECT_CAP = 400


def _payments(items: list[dict], typical: int) -> list[date]:
    """The dates of a bill's payments. One small charge beside steady ones, like a landlord's $25 fee, pays no rent."""
    recent = items[-8:]
    small = [x for x in recent if 2 * abs(x["amount_cents"]) < typical]
    whole = [abs(x["amount_cents"]) for x in recent if x not in small]
    if len(small) == 1 and max(whole) - min(whole) <= max(1000, 0.2 * typical):
        dates = _uniq_dates([x for x in items if x is not small[0]])
        if len(dates) > 2:
            return dates
    return _uniq_dates(items)


def pays_bill(r: dict, cents: int) -> bool:
    """A charge of this size can be the bill's payment: near its usual amount, or half to double when that varies."""
    typical = r["typical_cents"]
    return typical <= 2 * cents <= 4 * typical if r.get("variable") else abs(cents - typical) <= 0.2 * typical + 100


def _pay_pending(rows: list[dict], pending: list[dict], as_of: date) -> None:
    """A pending charge of a bill's size is its payment: the bank has already taken it off the available balance.
    With two bills at one shop, it pays only the one nearest its size."""
    bills = [(r, r.pop("if_paid")) for r in rows if "if_paid" in r]
    paid: dict[int, dict] = {}
    off = lambda i, t: abs(-t["amount_cents"] - bills[i][0]["typical_cents"])
    for t in pending:
        hits = [i for i, (r, if_paid) in enumerate(bills) if t["merchant_key"] == r["merchant_key"] and t["date"][:10] in if_paid
                and t["amount_cents"] < 0 and pays_bill(r, -t["amount_cents"])]
        if hits:
            i = min(hits, key=lambda i: (off(i, t), bills[i][0]["typical_cents"]))
            if i not in paid or off(i, t) < off(i, paid[i]):
                paid[i] = t
    for i, t in paid.items():
        r, if_paid = bills[i]
        nxt, _ = if_paid[t["date"][:10]]
        r.pop("unpaid_since", None)
        r.update(next_expected=nxt.isoformat(), late=nxt < as_of,
                 pending_charge={"account_id": t["account_id"], "amount_cents": -t["amount_cents"]})


def parse_cadence(value: str) -> tuple[str, list] | None:
    name, _, rest = (value or "").partition(":")
    if name in _STEP_DAYS or name in _STEP_MONTHS:
        return (name, []) if not rest else None
    if name == "semimonthly":
        try:
            days = sorted({int(x) for x in rest.split(",") if x.strip()})
        except ValueError:
            return None
        return (name, days) if len(days) == 2 and all(1 <= d <= 31 for d in days) else None
    if name == "dates":
        try:
            ds = sorted({date.fromisoformat(x.strip()) for x in rest.split(",") if x.strip()})
        except ValueError:
            return None
        return (name, ds) if ds else None
    return None


def _first_on_or_after(anchor: date, cadence: str, days: list, t: date) -> date | None:
    if cadence in _STEP_DAYS:
        n = _STEP_DAYS[cadence]
        k = -((anchor - t).days // n)
        return anchor + timedelta(days=n * k)
    if cadence in _STEP_MONTHS:
        n = _STEP_MONTHS[cadence]
        k = ((t.year - anchor.year) * 12 + t.month - anchor.month) // n - 1
        while _add_months(anchor, n * k) < t:
            k += 1
        while _add_months(anchor, n * (k - 1)) >= t:
            k -= 1
        return _add_months(anchor, n * k)
    if cadence == "semimonthly":
        y, m = t.year, t.month
        for _ in range(3):
            last = days_in_month(f"{y:04d}-{m:02d}")
            for d in days:
                c = date(y, m, min(d, last))
                if c >= t:
                    return c
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return None
    if cadence == "dates":
        return next((d for d in days if d >= t), None)
    return None


def _covers(r: dict, d: date) -> bool:
    if r["scope"] == "one":
        return r["from_date"][:10] == d.isoformat()
    if r["from_date"][:10] > d.isoformat():
        return False
    return not r.get("until_date") or d.isoformat() <= r["until_date"][:10]


def _newest(rules: list[dict], field: str, d: date) -> dict | None:
    hit = None
    for r in rules:
        if r["field"] == field and _covers(r, d):
            hit = r
    return hit


def _rule_start(r: dict) -> date:
    s = _parse(r["from_date"])
    if r["field"] == "day":
        try:
            s = min(s, _parse(r["value"]))
        except (TypeError, ValueError):
            pass
    return s


def _in_force(r: dict, t: date) -> bool:
    return _rule_start(r) <= t and (not r.get("until_date") or t.isoformat() <= r["until_date"][:10])


def _probe(gen_rules: list[dict], t: date) -> date:
    probe = t
    for r in gen_rules:
        if r["field"] == "day" and _rule_start(r) <= t < _parse(r["from_date"]) \
                and (not r.get("until_date") or t.isoformat() <= r["until_date"][:10]):
            probe = max(probe, _parse(r["from_date"]))
    return probe


def _shift_slot(days: list, frm: date, to: date) -> list:
    slot = _slot(days, frm)
    out = sorted({d for d in days if d != slot} | {to.day})
    return out if len(out) == len(days) else list(days)


def _slot(days: list, frm: date) -> int:
    last = days_in_month(frm.isoformat()[:7])
    hit = next((d for d in days if min(d, last) == frm.day), None)
    return hit if hit is not None else min(days, key=lambda d: (abs(min(d, last) - frm.day), d))


def _regime(base: tuple, gen_rules: list[dict], t: date) -> tuple:
    anchor, cad, days = base
    probe = _probe(gen_rules, t)
    for r in gen_rules:
        if not _in_force(r, probe):
            continue
        if r["field"] == "cadence":
            cad, days = parse_cadence(r["value"])
            anchor = _parse(r["from_date"])
        else:
            anchor = _parse(r["value"])
            if cad == "semimonthly":
                days = _shift_slot(days, _parse(r["from_date"]), anchor)
    return anchor, cad, days


def cadence_text(cad: str, days: list) -> str:
    if cad == "semimonthly":
        return "semimonthly:" + ",".join(str(d) for d in days)
    if cad == "dates":
        return "dates:" + ",".join(d.isoformat() for d in days)
    return cad


def gen_rules_of(rules: list[dict]) -> list[dict]:
    return [r for r in sorted((r for r in rules if not r.get("undone_at")), key=lambda r: r["id"])
            if r["scope"] == "forward" and r["field"] in ("cadence", "day") and _rule_ok(r)]


def cadence_in_force(base: str | None, rules: list[dict], t: date) -> str | None:
    gen = gen_rules_of(rules)
    probe = _probe(gen, t)
    if not any(_in_force(r, probe) for r in gen):
        return base
    pb = parse_cadence(base or "")
    if pb is None:
        pb = ("monthly", [])
        if not any(r["field"] == "cadence" and _in_force(r, probe) for r in gen):
            return base
    _, cad, days = _regime((t, *pb), gen, t)
    return cadence_text(cad, days)


ROLL_BACK_CADENCES = ("semimonthly", "monthly")


def prior_business_day(d: date) -> date:
    return d - timedelta(days=max(0, d.weekday() - 4))


def _anchor(s: dict) -> date:
    """The date a series counts on from: its next one, or in a short month an earlier one on its own day.
    A bill due on the 31st is due on Feb 28 and then on Mar 31."""
    nxt, day, n = _parse(s["next"]), int(s.get("due_day") or 0), _STEP_MONTHS.get(s["cadence"])
    if n and day > nxt.day == days_in_month(s["next"][:7]):
        for k in range(1, 5):
            earlier = on_day(_add_months(nxt.replace(day=1), -n * k), day)
            if earlier.day == day:
                return earlier
    return nxt


def _generate(s: dict, gen_rules: list[dict], as_of: date, horizon: date) -> list[date]:
    parsed = parse_cadence(s["cadence"]) if s.get("cadence") else None
    if not s.get("next") or parsed is None:
        return []
    nxt = _parse(s["next"])
    base = (_anchor(s), parsed[0], parsed[1])
    pulls = [_rule_start(r) for r in gen_rules if _rule_start(r) < nxt and (_rule_start(r) >= as_of or _parse(r["from_date"]) >= nxt)]
    start = min([nxt] + pulls)
    bounds = sorted({_rule_start(r) for r in gen_rules} | {_parse(r["until_date"]) + timedelta(days=1) for r in gen_rules if r.get("until_date")})
    stop = min(horizon, _parse(s["ends_on"])) if s.get("ends_on") else horizon
    out: list[date] = []
    t = start
    for _ in range(PROJECT_CAP * 3):
        if len(out) >= PROJECT_CAP or t > stop:
            break
        anchor, cad, days = _regime(base, gen_rules, t)
        if t < nxt and (anchor, cad, days) == base:
            t = nxt
            continue
        c = _first_on_or_after(anchor, cad, days, t)
        if c is None:
            nb = next((b for b in bounds if b > t), None)
            if nb is None:
                break
            t = nb
            continue
        nb = next((b for b in bounds if t < b <= c), None)
        if nb is not None:
            t = nb
            continue
        if c > stop:
            break
        out.append(c)
        t = c + timedelta(days=1)
    return out


def _last_due(s: dict) -> date:
    """The due date one step before a bill's next one."""
    nxt, cad = _parse(s["next"]), s["cadence"]
    if cad in _STEP_DAYS:
        return nxt - timedelta(days=_STEP_DAYS[cad])
    return _first_on_or_after(_anchor(s), cad, [], _add_months(nxt.replace(day=1), -_STEP_MONTHS[cad]))


def _still_owed(s: dict, gen: list[dict], rest: list[dict], as_of: date) -> set[date]:
    """Due dates gone by that you moved to a later day and that no charge has paid: they count until the new day has passed too."""
    since, cad = s.get("unpaid_since"), s.get("cadence")
    if since is None or not s.get("next") or cad not in SNAP_DAYS:
        return set()
    nxt, oldest = _parse(s["next"]), as_of - timedelta(days=SNAP_DAYS[cad])
    out = set()
    for r in rest:
        if r["field"] == "day" and since <= r["from_date"][:10] < s["next"]:
            due = _parse(r["from_date"])
            to = _newest(rest, "day", due)["value"] or ""
            if _rule_ok(r) and to[:10] >= oldest.isoformat():
                out.add(due)
    base, due = (_anchor(s), cad, []), _last_due(s)
    now = _regime(base, gen, due)  # moved from then on: the new day after the last due date
    if since <= due.isoformat() and now[0] != base[0] and now[1] == cad:
        to = _first_on_or_after(*now, due)
        if oldest <= to < nxt and to != due:
            out.add(to)
    return out


def _drop_rolled_collisions(seq: list[date], gen: list[dict], base: tuple) -> list[date]:
    out = list(seq)
    for d in seq:
        rolled = prior_business_day(d)
        if rolled == d or _regime((d, *base), gen, d)[1] not in ROLL_BACK_CADENCES:
            continue
        starts = [_rule_start(r) for r in gen if _rule_start(r) <= d and (not r.get("until_date") or d.isoformat() <= r["until_date"][:10])]
        if not starts:
            continue
        start = max(starts)
        out = [x for x in out if not (rolled <= x < start)]
    return out


def project(series: list[dict], rules: list[dict], as_of: date, horizon: date) -> dict:
    active = sorted((r for r in rules if not r.get("undone_at")), key=lambda r: r["id"])
    by_key: dict[str, list[dict]] = defaultdict(list)
    for r in active:
        by_key[r["series_key"]].append(r)
    keys = {s["key"] for s in series}
    unresolved = [r["id"] for r in active if r["series_key"] not in keys]
    occs: list[dict] = []
    summary: dict[str, dict] = {}
    for s in series:
        rs = by_key.get(s["key"], [])
        gen = [r for r in rs if r["scope"] == "forward" and r["field"] in ("cadence", "day") and _rule_ok(r)]
        rest = [r for r in rs if r["field"] in ("amount", "paycheck", "category", "skip") or (r["field"] == "day" and r["scope"] == "one")]
        mine = []
        gen = _snap_moves(s, gen, as_of)
        seq = _generate(s, gen, as_of, horizon)
        base_cad = parse_cadence(s.get("cadence") or "")
        if s.get("kind") == "pay" and gen and base_cad:
            seq = _drop_rolled_collisions(seq, gen, base_cad)
        rest = _snap_one(rest, seq, s.get("cadence") or "")
        owed = _still_owed(s, gen, rest, as_of)
        for d in [*sorted(owed), *seq]:
            late = d < as_of and (d in owed or bool(d == seq[0] and s.get("late")))
            if d < as_of and not late:
                continue
            used = [r["id"] for r in gen if _in_force(r, _probe(gen, d))]
            sk = _newest(rest, "skip", d)
            if sk is not None and (sk.get("value") or "1") != "0":
                continue
            o = {"key": s["key"], "label": s.get("label"), "kind": s.get("kind"), "orig_date": d.isoformat(), "date": d.isoformat(),
                 "amount_cents": s.get("amount_cents"), "base_cents": s.get("amount_cents"), "late": late,
                 "estimate": bool(s.get("estimate")), "uncertain": list(s.get("uncertain") or []), "category": s.get("category"),
                 "checking": s.get("checking", True), "source": s.get("source"), "account_id": s.get("account_id"),
                 "bill_id": s.get("bill_id"), "paycheck": None, "paid_early": False, "rules": used,
                 "cadence": _regime((d, *base_cad), gen, d)[1] if base_cad else s.get("cadence"),
                 "cadence_value": cadence_text(*_regime((d, *base_cad), gen, d)[1:]) if base_cad else s.get("cadence")}
            mv = _newest(rest, "day", d)
            if mv is None and s.get("kind") == "pay" and _regime((d, *parse_cadence(s["cadence"])), gen, d)[1] in ROLL_BACK_CADENCES:
                o["date"] = prior_business_day(d).isoformat()
            if mv is not None:
                try:
                    o["date"] = _parse(mv["value"]).isoformat()
                    o["late"] = o["late"] and o["date"] < as_of.isoformat()
                    o["rules"].append(mv["id"])
                except (TypeError, ValueError):
                    pass
            am = _newest(rest, "amount", d)
            if am is not None and str(am.get("value") or "").lstrip("-").isdigit():
                o["amount_cents"] = int(am["value"])
                o["rules"].append(am["id"])
            ca = _newest(rest, "category", d)
            if ca is not None and ca.get("value"):
                o["category"] = ca["value"]
                o["rules"].append(ca["id"])
            pc = _newest(rest, "paycheck", d)
            if pc is not None and pc.get("value"):
                o["paycheck"] = pc["value"]
                o["paid_early"] = pc["value"] == "paid"
                o["rules"].append(pc["id"])
            mine.append(o)
        mine.sort(key=lambda o: (o["date"], o["orig_date"]))
        occs.extend(mine)
        nxt = mine[0] if mine else None
        fwd = s.get("amount_cents")
        probe = _parse(nxt["orig_date"]) if nxt else as_of
        fam = next((r for r in reversed(rest) if r["field"] == "amount" and r["scope"] == "forward" and _covers(r, probe)), None)
        if fam is not None and str(fam.get("value") or "").isdigit():
            fwd = int(fam["value"])
        summary[s["key"]] = {"next": nxt, "forward_cents": fwd, "rules": [r["id"] for r in rs], "count": len(mine)}
    occs.sort(key=lambda o: (o["date"], o["key"]))
    return {"occurrences": occs, "series": summary, "unresolved": unresolved, "as_of": as_of.isoformat(), "horizon": horizon.isoformat()}


SNAP_DAYS = {"weekly": 2, "biweekly": 3, "semimonthly": 3, "monthly": 5, "quarterly": 10, "yearly": 20}


def _snap_one(rules: list[dict], seq: list[date], cadence: str) -> list[dict]:
    have = {d.isoformat() for d in seq}
    tol = SNAP_DAYS.get(cadence.partition(":")[0], 0)
    out = []
    for r in rules:
        if r["scope"] != "one" or r["from_date"][:10] in have or not tol or not seq:
            out.append(r)
            continue
        try:
            f = _parse(r["from_date"])
        except ValueError:
            out.append(r)
            continue
        near = min(seq, key=lambda d: (abs((d - f).days), d))
        out.append(dict(r, from_date=near.isoformat(), snapped_from=r["from_date"][:10]) if abs((near - f).days) <= tol else r)
    return out


def _snap_moves(s: dict, gen: list[dict], as_of: date) -> list[dict]:
    """A move from then on starts at a due day. An earlier version may have saved it a day or two beside the one we know now."""
    cad, out = s.get("cadence") or "", []
    tol = SNAP_DAYS.get(cad.partition(":")[0], 0) if s.get("next") else 0
    for r in gen:
        frm = _parse(r["from_date"])
        if r["field"] == "day" and tol:
            seq = _generate(s, out, as_of, frm + timedelta(days=tol))
            if cad in _STEP_DAYS or cad in _STEP_MONTHS:
                seq.append(_last_due(s))
            r, = _snap_one([dict(r, scope="one")], seq, cad)
        out.append(r)
    return out


def _rule_ok(r: dict) -> bool:
    if r["field"] == "cadence":
        return parse_cadence(r.get("value") or "") is not None
    try:
        _parse(r.get("value") or "")
        return True
    except ValueError:
        return False


def _dollar_account(account: dict) -> bool:
    return not account.get("currency_excluded") and account.get("currency", "USD") == "USD"


def _has_dollar_balance(account: dict) -> bool:
    return _dollar_account(account) and account.get("current_cents") is not None


def _checking_accounts(accounts: list[dict]) -> list[dict]:
    return [a for a in accounts if a["type"] == "depository" and a.get("subtype") == "checking"]


def _safe_totals(checking: list[dict], available: int, bills: int, estimates: int, unknown: int = 0) -> dict:
    ids = [a["account_id"] for a in checking if _has_dollar_balance(a)]
    excluded = [a["account_id"] for a in checking if not _has_dollar_balance(a)]
    complete = bool(ids) and not excluded and not unknown  # a bill of unknown amount is not $0
    basis = "available balance on checking, minus every bill expected before the next payday"
    if estimates:
        basis += " (incl. estimates from your list)"
    return {"account_ids": ids, "excluded_account_ids": excluded, "complete": complete, "unknown_bills_count": unknown,
            "known_safe_cents": available - bills, "safe_cents": available - bills if complete else None,
            "available_cents": available, "bills_cents": bills, "basis": basis if checking else "no checking account"}


def safe_to_spend(accounts: list[dict], recurring: list[dict], as_of: date, manual_bills: list[dict] | None = None,
                  payday_hint: date | None = None, projection: dict | None = None, next_payday: date | None = None,
                  payday_source: str | None = None) -> dict:
    checking = _checking_accounts(accounts)
    available = sum((a["available_cents"] if a.get("available_cents") is not None else a["current_cents"])
                    for a in checking if _has_dollar_balance(a))
    # Without an available balance the bank still counts a pending bill's money as there.
    bare = {a["account_id"] for a in checking if _has_dollar_balance(a) and a.get("available_cents") is None}
    available -= sum(r["pending_charge"]["amount_cents"] for r in recurring
                     if r["kind"] != "income" and counts_as_due(r) and r.get("pending_charge", {}).get("account_id") in bare)
    incomes = [r for r in recurring if r["kind"] == "income" and r["active"] and r["next_expected"]]
    incomes.sort(key=lambda r: -r["typical_cents"])
    payday = _parse(incomes[0]["next_expected"]) if incomes else payday_hint
    if next_payday is not None:
        payday = next_payday
    horizon = max(payday, as_of) if payday else (as_of + timedelta(days=14))
    if projection is not None:
        window = _SafeWindow(payday, horizon,
                             payday_source or ("deposits" if incomes else ("calendar" if payday_hint else None)),
                             next_payday is not None)
        return _safe_from_projection(accounts, projection, as_of, (checking, available), window)
    due = [r for r in recurring if r["active"] and r["kind"] in ("bill", "subscription", "debt_payment") and counts_as_due(r)
           and r["next_expected"] and (r.get("late") or as_of <= _parse(r["next_expected"]) <= horizon)]
    by_id = {a["account_id"]: a for a in accounts}
    checking_ids = {a["account_id"] for a in checking}
    left = {aid: max(0, (a.get("available_cents") if a.get("available_cents") is not None else a.get("current_cents") or 0))
            for aid, a in by_id.items() if a["type"] == "depository" and aid not in checking_ids and _dollar_account(a)}
    items = []
    for r in sorted(due, key=lambda r: r["next_expected"]):
        full = r["typical_cents"]
        basis = f"typical of {r.get('occurrences', '?')} charges"
        aid = r.get("account_id")
        covered = 0
        if aid in left:
            covered = min(full, left[aid])
            left[aid] -= covered
            other = (by_id[aid].get("subtype") or "other account")
            basis += f"; paid from {other}" + (f", which already holds {_fmt(covered)} of it" if covered else ", so checking has to fund it")
        items.append({"merchant": r["merchant"], "date": r["next_expected"], "amount_cents": full - covered, "bill_cents": full,
                      "covered_cents": covered, "late": bool(r.get("late")), "series_key": r.get("series_key") or f"{r['merchant']}|out",
                      "estimate": False, "basis": basis})
    estimates = 0
    for b in manual_bills or []:
        if b.get("keyed") and not b.get("matched"):
            if not b.get("active", 1) or b.get("ended") or not b.get("next_expected") or not b.get("amount_cents") \
                    or (b.get("paid_from") or "") in ("card", "elsewhere"):
                continue
            d = _parse(b["next_expected"])
            if b.get("late") or as_of <= d <= horizon:
                est = bool(b.get("estimate"))
                items.append({"merchant": b["label"], "date": d.isoformat(), "amount_cents": int(b["amount_cents"]), "bill_cents": int(b["amount_cents"]),
                              "covered_cents": 0, "late": bool(b.get("late")), "bill_id": b.get("id"), "estimate": est, "keyed": True,
                              "basis": b.get("basis") or "your amount and dates"})
                estimates += 1 if est else 0
            continue
        if not b.get("active", 1) or b.get("series_key") or not b.get("due_day") or (b.get("paid_from") or "") in ("card", "elsewhere"):
            continue
        d = next_due(int(b["due_day"]), as_of)
        if as_of <= d <= horizon and b.get("amount_cents"):
            items.append({"merchant": b["label"], "date": d.isoformat(), "amount_cents": int(b["amount_cents"]), "bill_cents": int(b["amount_cents"]),
                          "covered_cents": 0, "late": False,
                          "bill_id": b.get("id"), "estimate": True, "basis": "from your list; not seen in the bank data yet"})
            estimates += 1
    items.sort(key=lambda x: x["date"])
    bills = sum(x["amount_cents"] for x in items)
    return {
        **_safe_totals(checking, available, bills, estimates),
        "bills_count": len(items),
        "estimates": estimates,
        "until": horizon.isoformat(),
        "payday_known": payday is not None,
        "payday_source": "deposits" if incomes else ("calendar" if payday_hint else None),
        "bills": items,
    }


@dataclass(frozen=True)
class _SafeWindow:
    payday: date | None
    horizon: date
    source: str | None
    columns: bool


def _moved_in(value: str | None, within) -> bool:
    if value == "paid":
        return True
    if not value or value.lstrip("+-").isdigit():
        return False
    try:
        return within(_parse(value))
    except ValueError:
        return False


def _safe_due(occurrence: dict, as_of: date, window: _SafeWindow) -> bool:
    if occurrence.get("kind") not in ("bill", "subscription", "debt_payment") or not occurrence.get("checking", True):
        return False
    day = _parse(occurrence["date"])
    within = (lambda value: value < window.payday) if window.payday and window.payday > as_of else (lambda value: value <= window.horizon)
    if "column" in occurrence:
        return occurrence["column"] == "current" and (window.columns or occurrence.get("late") or within(day) or _moved_in(occurrence.get("paycheck"), within))
    return occurrence.get("late") or (as_of <= day and within(day))


def _safe_from_projection(accounts: list[dict], projection: dict, as_of: date,
                          funds: tuple[list[dict], int], window: _SafeWindow) -> dict:
    checking, available = funds
    payday, horizon, payday_source = window.payday, window.horizon, window.source
    by_id = {a["account_id"]: a for a in accounts}
    checking_ids = {a["account_id"] for a in checking}
    left = {aid: max(0, (a.get("available_cents") if a.get("available_cents") is not None else a.get("current_cents") or 0))
            for aid, a in by_id.items() if a["type"] == "depository" and aid not in checking_ids and _dollar_account(a)}
    items, estimates = [], 0
    for o in projection["occurrences"]:
        if not _safe_due(o, as_of, window):
            continue
        full = int(o["amount_cents"] or 0)
        known = o["amount_cents"] is not None
        basis = o.get("basis") or "projected"
        covered = 0
        aid = o.get("account_id")
        if aid in left:
            covered = min(full, left[aid])
            left[aid] -= covered
            other = (by_id[aid].get("subtype") or "other account")
            basis += f"; paid from {other}" + (f", which already holds {_fmt(covered)} of it" if covered else ", so checking has to fund it")
        it = {"merchant": o.get("label"), "date": o["date"], "amount_cents": full - covered if known else None, "bill_cents": o["amount_cents"], "covered_cents": covered,
              "late": bool(o.get("late")), "estimate": bool(o.get("estimate")), "basis": basis, "orig_date": o["orig_date"],
              "rules": list(o.get("rules") or [])}
        if o.get("source") == "detected":
            it["series_key"] = o["key"]
        else:
            it["bill_id"] = o.get("bill_id")
            it["keyed"] = o.get("source") == "keyed"
        items.append(it)
        estimates += 1 if it["estimate"] else 0
    items.sort(key=lambda x: x["date"])
    bills = sum(x["amount_cents"] or 0 for x in items)
    unknown = sum(x["amount_cents"] is None for x in items)
    return {
        **_safe_totals(checking, available, bills, estimates, unknown), "bills_count": len(items),
        "estimates": estimates, "until": horizon.isoformat(), "payday_known": payday is not None,
        "payday_source": payday_source, "bills": items,
    }


def checking_balance(accounts: list[dict], txns: list[dict]) -> dict:
    accounts = _checking_accounts(accounts)
    excluded = [a["account_id"] for a in accounts if not _has_dollar_balance(a)]
    checking = [a for a in accounts if _has_dollar_balance(a)]
    ids = {a["account_id"] for a in checking}
    pend: dict[str, list[int]] = defaultdict(list)
    for t in txns:
        if t.get("pending") and t.get("account_id") in ids and t.get("currency", "USD") == "USD":
            pend[t["account_id"]].append(t["amount_cents"])
    rows = []
    for a in checking:
        posted = a.get("current_cents") or 0
        avail = a.get("available_cents") if a.get("available_cents") is not None else posted
        rows.append({"account_id": a["account_id"], "name": a.get("name"), "mask": a.get("mask"), "available_cents": avail,
                     "posted_cents": posted, "pending_cents": sum(pend[a["account_id"]]), "pending_count": len(pend[a["account_id"]])})
    return {"available_cents": sum(r["available_cents"] for r in rows), "posted_cents": sum(r["posted_cents"] for r in rows),
            "pending_cents": sum(r["pending_cents"] for r in rows), "pending_count": sum(r["pending_count"] for r in rows),
            "accounts": rows, "complete": bool(rows) and not excluded, "excluded_account_ids": excluded,
            "basis": "checking accounts: available is the bank's figure (what safe to spend starts from); posted is the current balance; "
                     "pending is the charges (−) and deposits (+) the bank still lists as pending"}


def cash_after(safe: dict, day: str) -> int:
    return safe["available_cents"] - sum(b["amount_cents"] or 0 for b in safe["bills"] if b["date"] <= day)


def bills_on(day: date, as_of: date, recurring: list[dict], listed: list[dict], safe: dict, projection: dict | None = None) -> dict:
    from .statements import amount_for, credit_for
    iso = day.isoformat()
    items = []
    if projection is not None:
        return _bills_on_projection(day, as_of, recurring, listed, safe, projection)
    on_list = {b["series_key"]: b for b in listed if b.get("matched") and b.get("series_key") and b.get("active", 1)}
    for r in recurring:
        if (r["active"] and r["kind"] in ("bill", "subscription", "debt_payment") and counts_as_due(r) and r["next_expected"] == iso
                and not r.get("late")):
            if credit_for(on_list.get(r["series_key"]), day):
                continue
            st = amount_for(on_list.get(r["series_key"]), day)
            items.append({"merchant": r["merchant"], "merchant_key": r["merchant_key"], "series_key": r["series_key"],
                          "amount_cents": st if st is not None else (r["next_cents"] if r.get("next_cents") is not None else r["typical_cents"]),
                          "variable": bool(r["variable"]) and st is None, "estimate": False, "card": False, "statement": st is not None,
                          "basis": "the biller's statement" if st is not None else f"typical of {r.get('occurrences', '?')} charges"})
    from .bills import occurrences
    for b in listed:
        if b.get("keyed") and not b.get("matched"):
            nx = b.get("next_expected")
            if (not b.get("active", 1) or b.get("ended") or not nx or day.isoformat() < nx or (b.get("paid_from") or "") == "elsewhere"
                    or day not in occurrences(b, day, day, as_of) and day.isoformat() != nx or credit_for(b, day)):
                continue
        elif not b.get("active", 1) or b.get("matched") or b.get("series_key") or not b.get("due_day"):
            continue
        elif (b.get("paid_from") or "") == "elsewhere" or next_due(int(b["due_day"]), as_of) != day or credit_for(b, day):
            continue
        st = amount_for(b, day)
        if st is None and not b.get("amount_cents"):
            continue
        items.append({"merchant": b["label"], "merchant_key": None, "bill_id": b.get("id"),
                      "amount_cents": st if st is not None else int(b["next_cents"] if b.get("next_cents") is not None and day.isoformat() == b.get("next_expected")
                                                                    else b["amount_cents"]),
                      "variable": bool(b.get("variable")) and st is None, "estimate": st is None and (not b.get("keyed") or bool(b.get("estimate"))),
                      "card": (b.get("paid_from") or "") == "card",
                      "statement": st is not None,
                      "basis": "the biller's statement; not seen in the bank data yet" if st is not None else "from your list; not seen in the bank data yet"})
    return _bills_on_total(iso, items, safe)


def _bills_on_projection(day: date, as_of: date, recurring: list[dict], listed: list[dict], safe: dict, projection: dict) -> dict:
    from .statements import amount_for, credit_for
    iso = day.isoformat()
    occ = {o["key"]: o for o in projection["occurrences"] if o["date"] == iso and not o.get("late")
           and o.get("kind") in ("bill", "subscription", "debt_payment")}
    items = []
    on_list = {b["series_key"]: b for b in listed if b.get("matched") and b.get("series_key") and b.get("active", 1)}
    for r in recurring:
        o = occ.get(r.get("series_key"))
        if o is None or not (r["active"] and r["kind"] in ("bill", "subscription", "debt_payment") and counts_as_due(r)):
            continue
        if credit_for(on_list.get(r["series_key"]), day):
            continue
        st = amount_for(on_list.get(r["series_key"]), day)
        items.append({"merchant": r["merchant"], "merchant_key": r["merchant_key"], "series_key": r["series_key"],
                      "amount_cents": st if st is not None else int(o["amount_cents"] or 0),
                      "variable": bool(r["variable"]) and st is None, "estimate": False, "card": False, "statement": st is not None,
                      "basis": "the biller's statement" if st is not None else f"typical of {r.get('occurrences', '?')} charges"})
    for b in listed:
        o = occ.get(f"bill:{b.get('id')}")
        if o is None or not b.get("active", 1) or b.get("matched") or (b.get("paid_from") or "") == "elsewhere" or credit_for(b, day):
            continue
        st = amount_for(b, day)
        if st is None and not o.get("amount_cents"):
            continue
        items.append({"merchant": b["label"], "merchant_key": None, "bill_id": b.get("id"),
                      "amount_cents": st if st is not None else int(o["amount_cents"]),
                      "variable": bool(b.get("variable")) and st is None, "estimate": st is None and (not b.get("keyed") or bool(b.get("estimate"))),
                      "card": (b.get("paid_from") or "") == "card", "statement": st is not None,
                      "basis": "the biller's statement; not seen in the bank data yet" if st is not None else "from your list; not seen in the bank data yet"})
    return _bills_on_total(iso, items, safe)


def _bills_on_total(iso: str, items: list[dict], safe: dict) -> dict:
    counted = {(x.get("series_key") or x.get("bill_id")): x.get("bill_cents", x["amount_cents"]) for x in safe["bills"]
               if x.get("series_key") or x.get("bill_id")}
    extra = 0
    for x in items:
        k = x.get("series_key") or x.get("bill_id")
        if x["card"]:
            continue
        if k not in counted:
            extra += x["amount_cents"]
        elif x["statement"]:
            extra += x["amount_cents"] - counted[k]
    return {"date": iso, "bills": items, "total_cents": sum(x["amount_cents"] for x in items if not x["card"]),
            "cash_after_cents": cash_after(safe, iso) - extra if items and safe.get("complete", True) else None, "estimate": any(x["estimate"] or x["variable"] for x in items),
            "basis": "available on checking, minus every bill expected up to that day (the safe-to-spend list), minus these"}


def spend_between(txns: list[dict], start: date, end: date) -> dict:
    a, b = start.isoformat(), end.isoformat()
    rows = [t for t in txns if a <= t["date"] <= b and is_spend(t)]
    return {"from": a, "to": b, "spent_cents": sum(-t["amount_cents"] for t in rows), "count": len(rows),
            "basis": f"posted and pending charges dated {a} to {b}, refunds netted, transfers and income excluded"}


UNUSUAL_MIN_CENTS = 15000
UNUSUAL_SHARE = 0.5
UNUSUAL_SHARE_FLOOR = 5000
UNUSUAL_ROUTINE = 3


def unusual_charges(txns: list[dict], ts_nodes: dict, recurring: list[dict], since: str, as_of: date) -> list[dict]:
    expected = {}
    for r in recurring:
        if r["kind"] in ("bill", "subscription", "debt_payment"):
            expected[r["merchant_key"]] = r["typical_cents"]
    window = (as_of - timedelta(days=180)).isoformat()
    out = []
    for t in txns:
        if t["date"] < since or t["amount_cents"] >= 0 or not is_spend(t):
            continue
        out_c = -t["amount_cents"]
        cat = t["category"]
        while (ts_nodes.get(cat) or {}).get("depth", 0) > 1:
            cat = ts_nodes[cat]["parent_id"]
        typ = (ts_nodes.get(cat) or {}).get("typical_cents")
        big = out_c >= UNUSUAL_MIN_CENTS
        share = bool(typ) and out_c >= UNUSUAL_SHARE * typ and out_c >= UNUSUAL_SHARE_FLOOR
        if not (big or share):
            continue
        usual = expected.get(t["merchant_key"])
        if usual is not None and abs(out_c - usual) <= max(1000, 0.2 * usual):
            continue
        prior = sum(1 for x in txns if x["merchant_key"] == t["merchant_key"] and x["transaction_id"] != t["transaction_id"]
                    and window <= x["date"] < t["date"] and -x["amount_cents"] >= 0.8 * out_c)
        if prior >= UNUSUAL_ROUTINE:
            continue
        out.append({"id": t["transaction_id"], "event_id": t.get("pending_transaction_id") or t["transaction_id"], "merchant": t["merchant"],
                    "merchant_key": t["merchant_key"], "amount_cents": t["amount_cents"], "date": t["date"], "pending": bool(t.get("pending")),
                    "category": cat, "confirmed": bool(t.get("confirmed")), "typical_cents": typ,
                    "why": "share" if share and not big else "big"})
    out.sort(key=lambda u: (u["date"], -u["amount_cents"]), reverse=True)
    return out


def net_worth(accounts: list[dict]) -> dict:
    excluded = [a for a in accounts if not _dollar_account(a)]
    if excluded:
        accounts = [a for a in accounts if _dollar_account(a)]
    cash = sum(a.get("current_cents") or 0 for a in accounts if a["type"] == "depository")
    cards = sum(a.get("current_cents") or 0 for a in accounts if a["type"] == "credit")
    investments = sum(a.get("current_cents") or 0 for a in accounts if a["type"] == "investment")
    loans = sum(a.get("current_cents") or 0 for a in accounts if a["type"] == "loan")
    result = {"cash_cents": cash, "cards_cents": cards, "bank_cents": cash - cards, "investments_cents": investments,
            "loans_cents": loans, "assets_cents": cash + investments, "liabilities_cents": cards + loans,
            "total_cents": cash + investments - cards - loans}
    if excluded:
        reasons = []
        for a in excluded:
            missing = a.get("current_cents") is None and not a.get("currency_excluded")
            reasons.append({"account_id": a.get("account_id"),
                            "reasons": ["balance_unavailable" if missing else "unsupported_currency"]})
        result.update(complete=False, excluded_account_ids=[a.get("account_id") for a in excluded], exclusions=reasons)
    return result


def utilization(accounts: list[dict]) -> dict:
    cards = []
    used = limit = 0
    for a in accounts:
        if a["type"] != "credit":
            continue
        bal, lim = a.get("current_cents") or 0, a.get("limit_cents") or 0
        pct = round(100 * bal / lim, 1) if lim else None
        cards.append({"account_id": a["account_id"], "name": a["name"], "balance_cents": bal, "limit_cents": lim, "pct": pct})
        used += bal
        limit += lim
    return {"cards": cards, "balance_cents": used, "limit_cents": limit,
            "pct": round(100 * used / limit, 1) if limit else None}


def _fmt(cents: int) -> str:
    sign, dollars = "−" if cents < 0 else "", abs(cents) / 100
    return f"{sign}${dollars:,.0f}" if abs(cents) >= 10000 else f"{sign}${dollars:,.2f}"


def _pct(a: int, b: int) -> int:
    return round(100 * (a / b - 1)) if b else 0


INSIGHT_MIN_BASE_CENTS = 10000  # a typical month or income under $100 is too thin to compare against


def insights(txns: list[dict], recurring: list[dict], accounts: list[dict], as_of: date, tax: Taxonomy | None = None,
             ts: dict | None = None, safe: dict | None = None, subs: list[dict] | None = None) -> list[dict]:
    """Each insight: a short `title` (the headline), `figures` (the numbers behind it, for a visual), the full `text`,
    a `basis` and a `link` to the evidence."""
    tax = tax or Taxonomy.default()
    ts = ts or true_spend(txns, tax, as_of)
    out = []
    cur, day = ts["current"], as_of.day
    if safe:
        if safe.get("complete", True) and safe["bills_count"]:
            n, after = safe["bills_count"], safe["safe_cents"]
            out.append({"kind": "cash", "title": f"{_fmt(after)} left after bills" if after >= 0 else f"{_fmt(-after)} short for bills",
                        "text": f"{n} bill{'s' if n > 1 else ''} ({_fmt(safe['bills_cents'])}) come out before "
                        f"{'payday' if safe['payday_known'] else 'the 14-day mark'}; cash after them is {_fmt(after)}.",
                        "figures": {"bills_cents": safe["bills_cents"], "count": n, "after_cents": after, "until": "payday" if safe["payday_known"] else "14 days"},
                        "link": "#/bills", "basis": safe["basis"], "estimate": safe.get("estimates", 0) > 0})
    tot = ts["totals"]
    typ = tot["typical_cents"]
    if typ and typ >= INSIGHT_MIN_BASE_CENTS and day >= 5 and tot["projection_cents"] is not None:
        proj = tot["projection_cents"]
        diff = _pct(proj, typ)
        if abs(diff) >= 8:
            out.append({"kind": "pace", "title": f"On pace for {_fmt(proj)}",
                        "text": f"At this pace the month lands near {_fmt(proj)}, {abs(diff)}% {'above' if diff > 0 else 'below'} a typical month ({_fmt(typ)}).",
                        "figures": {"so_far_cents": tot["this_month_cents"], "projection_cents": proj, "typical_cents": typ},
                        "link": "#/spend", "basis": ts["basis"]["projection"], "estimate": True})
    movers = []
    for nid, n in ts["nodes"].items():
        expected = n.get("typical_to_day_cents")
        # by-day comparisons are noise in the first days of a month or with under 3 months to compare
        if expected is None or n["role"] not in FLEX_ROLES or n["depth"] == 0 or day < 5 or n["typical_months"] < 3:
            continue
        diff = n["this_month_cents"] - expected
        if expected >= 2000 and abs(diff) >= max(2500, 0.3 * expected):
            movers.append((abs(diff), nid, diff, expected))
    movers.sort(reverse=True)
    for _, nid, diff, expected in movers[:2]:
        n = ts["nodes"][nid]
        out.append({"kind": "mover", "title": f"{n['label']}: {_fmt(abs(int(diff)))} {'more' if diff > 0 else 'less'} than usual",
                    "text": f"{n['label']} is {_fmt(abs(int(diff)))} {'above' if diff > 0 else 'below'} its usual by day {day} ({_fmt(n['this_month_cents'])} so far; a typical month had {_fmt(int(expected))} by this day).",
                    "figures": {"category": nid, "so_far_cents": n["this_month_cents"], "usual_cents": int(expected), "day": day},
                    "link": f"#/category?id={nid}&month={cur}", "basis": f"usual by day {day} = {ts['basis']['typical_to_day']}", "estimate": False})
    ti = tot["typical_income_cents"]
    if ti:
        fixed = sum(n["typical_cents"] or 0 for n in ts["nodes"].values() if n["depth"] == 0 and n["role"] in ("fixed", "subscription", "debt"))
        # income under $100, or under half the bills, means paychecks are not being seen: a share of it would mislead
        if fixed and ti >= INSIGHT_MIN_BASE_CENTS and fixed <= 2 * ti:
            share = round(100 * fixed / ti)
            out.append({"kind": "load", "title": f"Bills take {share}% of income",
                        "text": f"Fixed bills, subscriptions and debt payments take about {share}% of a typical month's income ({_fmt(fixed)} of {_fmt(ti)}).",
                        "figures": {"bills_cents": fixed, "income_cents": ti},
                        "link": "#/spend", "basis": "typical = median of recent full months, for both sides; shown only when typical income is $100 or more and at least half the bills", "estimate": False})
    if subs is None:
        subs = [r for r in recurring if is_subscription(r) and r["active"] and counts_as_due(r)]
    unknown = sum(1 for r in subs if not r["yearly_cents"])
    if len(subs) > unknown:
        yearly = sum(r["yearly_cents"] for r in subs)
        monthly = yearly // 12
        out.append({"kind": "subs", "title": f"Subscriptions: {_fmt(monthly)} a month",
                    "text": f"{len(subs)} subscription{'s add' if len(subs) > 1 else ' adds'} up to {_fmt(monthly)} a month ({_fmt(yearly)} a year)"
                            + (f", with {unknown} amount{'s' if unknown > 1 else ''} unavailable." if unknown else "."),
                    "figures": {"count": len(subs), "monthly_cents": monthly, "yearly_cents": yearly, "unknown_count": unknown},
                    "link": "#/bills?view=subs", "basis": "active subscriptions seen in the bank or added by you; a free trial counts once it ends", "estimate": False})
    since60 = (as_of - timedelta(days=75)).isoformat()
    fresh = [r for r in recurring if r["active"] and r["kind"] != "income" and (r.get("first_seen") or "") >= since60]
    changed = [r for r in recurring if r["active"] and r.get("price_change")]
    if fresh:
        r = fresh[0]
        out.append({"kind": "new", "title": f"New repeat charge: {r['merchant']}",
                    "text": f"New recurring charge: {r['merchant']} ({_fmt(r['typical_cents'])} {r['cadence']}), first seen {r['first_seen']}.",
                    "figures": {"amount_cents": r["typical_cents"], "cadence": r["cadence"], "first_seen": r["first_seen"]},
                    "link": f"#/merchant?key={r.get('merchant_key', '')}", "basis": "a merchant that started repeating in the last 75 days", "estimate": False})
    for r in changed[:1]:
        pc = r["price_change"]
        up = pc["to_cents"] > pc["from_cents"]
        out.append({"kind": "changed", "title": f"{r['merchant']} went {'up' if up else 'down'} {abs(_pct(pc['to_cents'], pc['from_cents']))}%",
                    "text": f"{r['merchant']} changed from {_fmt(pc['from_cents'])} to {_fmt(pc['to_cents'])} ({'+' if up else ''}{_pct(pc['to_cents'], pc['from_cents'])}%).",
                    "figures": {"from_cents": pc["from_cents"], "to_cents": pc["to_cents"]},
                    "link": f"#/merchant?key={r.get('merchant_key', '')}", "basis": "median of the last 3 charges vs the 3 before", "estimate": False})
    since = (as_of - timedelta(days=90)).isoformat()
    fees = [t for t in txns if role_of(t, tax) == "fees" and t["amount_cents"] < 0 and t["date"] >= since]
    if fees:
        total = -sum(t["amount_cents"] for t in fees)
        out.append({"kind": "fees", "title": f"Fees and interest: {_fmt(total)}",
                    "text": f"Fees and interest cost {_fmt(total)} in the last 90 days ({len(fees)} charge{'s' if len(fees) > 1 else ''}).",
                    "figures": {"total_cents": total, "count": len(fees), "days": 90},
                    "link": "#/category?id=fees", "basis": "charges in Fees & interest, last 90 days", "estimate": False})
    return out


def price_change(items: list[dict]) -> dict | None:
    amts = [abs(t["amount_cents"]) for t in sorted(items, key=lambda x: x["date"]) if not t.get("pending")]
    if len(amts) < 6:
        return None
    a, b = statistics.median(amts[-6:-3]), statistics.median(amts[-3:])
    if abs(b - a) >= max(200, 0.1 * a):
        return {"from_cents": int(a), "to_cents": int(b)}
    return None


def monthly_series(items: list[dict], months: list[str]) -> list[dict]:
    by = defaultdict(int)
    cnt = defaultdict(int)
    for t in items:
        by[month_of(t["date"])] += -t["amount_cents"]
        cnt[month_of(t["date"])] += 1
    return [{"month": m, "cents": by.get(m, 0), "count": cnt.get(m, 0)} for m in months]


def detail_stats(items: list[dict], as_of: date) -> dict:
    items = counting(items)
    posted = [t for t in items if not t.get("pending")]
    outs = [-t["amount_cents"] for t in posted if t["amount_cents"] < 0]
    year = as_of.isoformat()[:4]
    this_year = sum(-t["amount_cents"] for t in posted if t["date"].startswith(year))
    return {
        "count": len(items), "pending_count": len(items) - len(posted),
        "all_time_cents": sum(-t["amount_cents"] for t in posted),
        "this_year_cents": this_year,
        "avg_cents": int(sum(outs) / len(outs)) if outs else None,
        "min_cents": min(outs) if outs else None,
        "max_cents": max(outs) if outs else None,
        "first": min((t["date"] for t in items), default=None),
        "last": max((t["date"] for t in items), default=None),
        "price_change": price_change(posted),
        "basis": "posted charges; refunds net against the total; pending shown but not in the totals",
    }


def on_time(items: list[dict], due_day: int | None, tol: int = 3) -> list[dict]:
    out = []
    if not due_day:
        return out
    for t in sorted(items, key=lambda x: x["date"]):
        if t.get("pending"):
            continue
        d = _parse(t["date"])
        due = d.replace(day=min(due_day, days_in_month(t["date"][:7])))
        delta = (d - due).days
        if delta > 15:
            nd = _add_months(due, 1)
            delta = (d - nd).days
        elif delta < -15:
            pd = _add_months(due, -1)
            delta = (d - pd).days
        out.append({"date": t["date"], "days": delta, "status": "late" if delta > tol else ("early" if delta < -tol else "on time"), "amount_cents": -t["amount_cents"]})
    return out


SNAPSHOT_TOL = 100
SNAPSHOT_LAG_DAYS = (2, 3)


def _snapshot_day(fetched_at: str) -> date | None:
    try:
        return date.fromisoformat(str(fetched_at)[:10])
    except (TypeError, ValueError):
        return None


def _late_rows(txns: list[dict], fetched_at: str) -> list[dict]:
    try:
        at = datetime.fromisoformat(str(fetched_at).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return []
    out = []
    for t in txns:
        try:
            up = datetime.fromisoformat(str(t.get("updated_at") or "").replace("Z", "+00:00"))
        except ValueError:
            continue
        if (up.tzinfo is None) == (at.tzinfo is None) and up > at:
            out.append(t)
    return out


def reconcile(txns: list[dict], accounts: list[dict], tax: Taxonomy, as_of: date, ts: dict | None = None,
              safe: dict | None = None, referenced_categories: list[str] | None = None,
              history: dict[str, list[dict]] | None = None, recurring: list[dict] | None = None,
              bank_amounts: dict[str, int] | None = None, receipts: dict | None = None, statements: dict | None = None,
              folders: dict | None = None, planner: dict | None = None) -> dict:
    ts = ts or true_spend(txns, tax, as_of)
    checks = []
    cadence_tol = {n: tol for n, _, tol in CADENCES}
    by_series = {r.get("series_key"): r for r in (recurring or []) if r.get("series_key")}

    bad_months = 0
    own: dict[str, dict[str, int]] = {m: defaultdict(int) for m in ts["months"]}
    for t in txns:
        m = month_of(t["date"])
        if m in own and is_spend(t):
            own[m][t["category"]] += -t["amount_cents"]
    bad_nodes = 0
    for m in ts["months"]:
        in_month = [t for t in txns if month_of(t["date"]) == m]
        total = sum(t["amount_cents"] for t in counting(in_month))
        spend = sum(v for n, v in ts["by_month"][m].items() if tax.depth(n) == 0)
        recon = ts["income_by_month"][m] + ts["transfers_by_month"][m] - spend
        n_roles = sum(1 for t in in_month if role_of(t, tax) == "income") + sum(1 for t in in_month if role_of(t, tax) == "transfer") \
            + sum(1 for t in in_month if is_spend(t)) + len(in_month) - len(counting(in_month))
        if recon != total or n_roles != len(in_month):
            bad_months += 1
        bm = ts["by_month"][m]
        for nid in set(bm) | set(own[m]):
            kids = sum(bm.get(c, 0) for c in tax.children.get(nid, []))
            if bm.get(nid, 0) != own[m].get(nid, 0) + kids:
                bad_nodes += 1
    checks.append({"id": "partition", "label": "Every transaction counted once", "ok": bad_months == 0 and bad_nodes == 0,
                   "detail": f"{len(ts['months'])} months checked, {bad_months} off; {bad_nodes} nodes not equal to own rows + children",
                   "basis": "income + transfers − spend equals the sum of the month's transactions; charges dated after today wait for their day; every row has one role; "
                            "every category at every level equals its own rows plus its subcategories"})

    ids = [t["transaction_id"] for t in txns]
    held = [t for t in txns if t.get("pending") and t.get("role") != "superseded"]
    pend_ids = {t["transaction_id"] for t in held} | {t["split_of"] for t in held if t.get("split_of")}
    twins = sum(1 for t in txns if not t.get("pending") and t.get("pending_transaction_id") in pend_ids)
    dup = len(ids) - len(set(ids))
    posted_sig: dict[tuple, int] = defaultdict(int)
    for t in txns:
        if not t.get("pending") and not t.get("split_of"):
            posted_sig[(t["account_id"], t["date"], t["amount_cents"], (t.get("name") or "").lower())] += 1
    lookalike = sum(n - 1 for n in posted_sig.values() if n > 1)
    unlinked = 0
    for p in txns:
        if not p.get("pending"):
            continue
        pd_ = _parse(p["date"])
        if any(not q.get("pending") and q["account_id"] == p["account_id"] and q["amount_cents"] == p["amount_cents"]
               and q["merchant_key"] == p["merchant_key"] and 0 <= (_parse(q["date"]) - pd_).days <= 5 for q in txns):
            unlinked += 1
    checks.append({"id": "pending", "label": "Pending never counted twice", "ok": twins == 0 and dup == 0,
                   "detail": f"{len({t.get('split_of') or t['transaction_id'] for t in txns if t.get('pending')})} pending, {twins} with a posted twin, {dup} duplicate ids; notes: {lookalike} look-alike posted rows, {unlinked} pending rows resembling a posted one",
                   "basis": "a posted transaction whose pending version is still in the store would count twice; the notes are worth a look, not failures"})

    off = inconsistent = compared = lagged = 0
    lag_accts: set[str] = set()
    for a in accounts:
        own_t = [t for t in txns if t["account_id"] == a["account_id"]]
        credit_acct = a["type"] == "credit"
        sign = -1 if credit_acct else 1
        hist = daily_balances(a.get("current_cents") or 0, own_t, as_of, 400, credit=credit_acct)
        if hist[-1][1] != (a.get("current_cents") or 0):
            off += 1
        flows: dict[str, int] = defaultdict(int)
        for t in own_t:
            if not t.get("pending"):
                flows[t["date"][:10]] += t["amount_cents"]
        for (d0, b0), (d1, b1) in zip(hist, hist[1:]):
            if b1 - b0 != sign * flows.get(d1, 0):
                inconsistent += 1
                break
        eod = {d: b for d, b in hist}
        first = hist[0][0]
        posted = [t for t in own_t if not t.get("pending")]
        # Investments and loans change value without a transaction, so their past balances cannot be walked back.
        # Nor can a card's whose bank gave both signs: which of the two was debt is not known.
        snaps = (history or {}).get(a["account_id"], [])
        unsigned = a.get("owed_unsigned")
        given = [s.get("current_cents") or 0 for s in snaps]
        if not (a["type"] == "depository" or credit_acct and not (unsigned and given and min(given) < 0 < max(given))):
            snaps = []
        for snap in snaps:
            sd = _snapshot_day(snap.get("fetched_at"))
            cur = snap.get("current_cents")
            if sd is None or cur is None or sd.isoformat() < first or sd >= as_of:
                continue
            cur = abs(cur) if unsigned else cur
            compared += 1
            late = _late_rows(posted, snap.get("fetched_at"))
            cands = []
            for day in (sd, sd - timedelta(days=1)):
                e = eod.get(day.isoformat())
                if e is None:
                    continue
                cands.append(e)
                lag = sum(t["amount_cents"] for t in late if t["date"][:10] <= day.isoformat())
                if lag:
                    cands.append(e - sign * lag)
            if any(abs(c - cur) <= SNAPSHOT_TOL for c in cands):
                continue
            if any((e := eod.get((sd - timedelta(days=k)).isoformat())) is not None and abs(e - cur) <= SNAPSHOT_TOL for k in SNAPSHOT_LAG_DAYS):
                lagged += 1
                lag_accts.add(a["account_id"])
            else:
                off += 1
    checks.append({"id": "balances", "label": "Balances match the bank", "ok": off == 0 and inconsistent == 0,
                   "detail": f"{len(accounts)} accounts, {compared} past snapshots compared, {off} off, {inconsistent} accounts with an inconsistent walk-back; "
                             f"notes: {lagged} snapshots on {len(lag_accts)} accounts matched {SNAPSHOT_LAG_DAYS[0]}-{SNAPSHOT_LAG_DAYS[-1]} days behind the rows (bank lag)",
                   "basis": "the balance shown is the bank's latest figure; for cash accounts and cards, walking it back through the posted transactions reproduces the bank's earlier snapshots "
                            "(on the fetch's day or the day before, leaving out rows the bank posted, back-dated, after that fetch). A snapshot that matches only "
                            "2-3 days earlier is the bank's balance trailing rows the feed already had: a note, not a failure"})

    sign_bad = holds = 0
    for a in accounts:
        cur, avail, lim = a.get("current_cents"), a.get("available_cents"), a.get("limit_cents")
        own_pending = sum(-t["amount_cents"] for t in txns if t["account_id"] == a["account_id"] and t.get("pending"))
        if a["type"] == "credit" and cur is not None and avail is not None and lim:
            if abs((lim - cur - avail) - own_pending) > 100 and abs(lim - cur - avail) > 100:
                sign_bad += 1
        elif a["type"] == "depository" and cur is not None and avail is not None:
            if avail > cur + 100 and abs((cur - own_pending) - avail) > 100:
                sign_bad += 1
            elif (cur - own_pending) - avail > 100:
                holds += 1
    checks.append({"id": "signs", "label": "Card and checking signs verified", "ok": sign_bad == 0,
                   "detail": f"{len(accounts)} accounts, {sign_bad} inconsistent; notes: {holds} with a hold beyond the pending charges",
                   "basis": "a card's limit − owed = available (pending aside); checking available ≤ current, unless pending deposits make up the difference (a wrong balance figure is caught by the snapshot walk-back)"})

    if safe:
        keys = [(b.get("series_key") or f"bill:{b.get('bill_id')}", b.get("orig_date") or b.get("date")) for b in safe["bills"]]
        double = 0
        for b in safe["bills"]:
            sk = b.get("series_key")
            if not sk or not b.get("date"):
                continue
            ser = by_series.get(sk) or {}
            mk = ser.get("merchant_key") or sk.rsplit("|", 1)[0]
            cad = ser.get("cadence")
            tol = cadence_tol.get(cad, 5)
            due = _parse(b["date"])
            typ = ser.get("typical_cents") or 0

            def in_band(t: dict) -> bool:
                return not ser or (abs(abs(t["amount_cents"]) - typ) <= 0.12 * typ + 100 if ser.get("band") else pays_bill(ser, -t["amount_cents"]))
            if any(t["merchant_key"] == mk and t["amount_cents"] < 0 and abs((_parse(t["date"]) - due).days) <= tol
                   and (t.get("pending") or _parse(t["date"]) <= as_of) and in_band(t) for t in txns):
                double += 1
        payees = [((b.get("merchant") or "").strip().lower(), b.get("orig_date") or b.get("date")) for b in safe["bills"]]
        same_payee = len(payees) - len(set(payees))
        ok = len(keys) == len(set(keys)) and sum(b["amount_cents"] or 0 for b in safe["bills"]) == safe["bills_cents"] \
            and safe["available_cents"] - safe["bills_cents"] == safe.get("known_safe_cents", safe["safe_cents"]) and double == 0 and same_payee == 0
        checks.append({"id": "safe", "label": "Safe to spend adds up", "ok": ok,
                       "detail": f"{len(keys)} bills, {len(keys) - len(set(keys))} duplicate keys, {double} already charged this cycle, {same_payee} payees listed twice",
                       "basis": "available − bills = safe; no bill counted twice, including one whose charge is already pending or posted"})

    problems = tax.check()
    missing = sum(1 for c in (referenced_categories or []) if c not in tax.nodes)
    unresolved = sum(1 for t in txns if t["category"] not in tax.nodes)
    unconfirmed = sum(1 for t in txns if not t.get("confirmed") and is_spend(t))
    checks.append({"id": "taxonomy", "label": "Categories resolve", "ok": not problems and missing == 0 and unresolved == 0,
                   "detail": f"{len(tax.nodes)} nodes, {len(problems)} tree problems, {missing} dangling references, {unresolved} rows on a missing node, {unconfirmed} unconfirmed spend rows",
                   "basis": "every category used by a row, an edit, a rule, a plan or a merchant exists in the tree"})

    on_archived = sum(1 for t in txns if t["category"] in tax.nodes and not tax.active(t["category"]))
    n_arch = sum(1 for n in tax.nodes.values() if n.get("archived"))
    checks.append({"id": "archived", "label": "No money on a retired category", "ok": on_archived == 0,
                   "detail": f"{n_arch} retired categories, {on_archived} rows still on one",
                   "basis": "a merged or archived category keeps no rows; they move to the merge target or the parent"})

    groups: dict[str, list[dict]] = defaultdict(list)
    for t in txns:
        if t.get("split_of"):
            groups[t["split_of"]].append(t)
    present = {t["transaction_id"] for t in txns if not t.get("split_of")}
    off_sum = kept = 0
    for sid, parts in groups.items():
        bank = (bank_amounts or {}).get(sid, parts[0].get("split_total_cents"))
        if bank is None or sum(p["amount_cents"] for p in parts) != bank or len(parts) < 2 \
                or any(p.get("split_total_cents") != bank for p in parts):
            off_sum += 1
        if sid in present:
            kept += 1
    checks.append({"id": "splits", "label": "Splits add up", "ok": off_sum == 0 and kept == 0,
                   "detail": f"{len(groups)} split transactions, {sum(len(p) for p in groups.values())} parts, {off_sum} not adding up, "
                             f"{kept} still counted whole alongside their parts",
                   "basis": "the parts of a split add up to the bank's amount for that transaction, and the whole row is replaced by its parts"})

    if receipts is not None:
        checks += receipt_checks(receipts, bank_amounts if bank_amounts is not None else
                                 {t.get("split_of") or t["transaction_id"]: t.get("split_total_cents", t["amount_cents"]) for t in txns})
    if statements is not None:
        checks.append(statement_check(statements))
    if folders is not None:
        from . import folders as foldersmod
        checks += foldersmod.checks(folders, txns, tax, ts)
    if planner is not None:
        from . import planner as plannermod
        checks += plannermod.checks(planner["projection"], planner["plan"], safe or planner["safe"], recurring or [])

    return {"ok": all(c["ok"] for c in checks), "checks": checks, "as_of": as_of.isoformat(),
            "transactions": len(txns), "accounts": len(accounts)}


def statement_check(st: dict) -> dict:
    billers = set(st.get("billers") or ())
    keys = list(st.get("bill_keys") or ())
    mapped = set(keys)
    nt = set(st.get("not_tracked") or ())
    asking = set(st.get("open") or ())
    homeless = billers - mapped - nt - asking
    twice = sum(1 for k in mapped if keys.count(k) > 1)
    stale = len(asking & (mapped | nt))
    return {"id": "statements", "label": "Every statement has a home", "ok": not homeless and not twice and not stale,
            "detail": f"{len(billers)} billers with statements: {len(billers & mapped)} on a bill, {len(billers & asking)} asking under "
                      f"Check these, {len(billers & nt)} not tracked; {len(homeless)} with no home, {twice} on two bills, "
                      f"{stale} asked again after an answer",
            "basis": "each biller's statements show on one bill of your list, wait as one Check these question, or were "
                     "answered \"Not a bill I track\""}


RECEIPT_NOT_COUNTING = ("deleted", "duplicate")
LIVE_LINKS = ("linked", "pending_hint")


def receipt_counts(r: dict) -> bool:
    return r.get("status") not in RECEIPT_NOT_COUNTING and not (r.get("status") == "asked" and r.get("duplicate_of"))


def receipt_checks(rc: dict, bank_amounts: dict[str, int]) -> list[dict]:
    recs: dict = {int(k): v for k, v in (rc.get("receipts") or {}).items()}
    links = rc.get("links") or []
    splits = rc.get("splits") or []
    mine = [s for s in splits if s.get("source") == "receipt"]
    out = []

    rows_by: dict[tuple, list[dict]] = defaultdict(list)
    for s_ in mine:
        rows_by[(s_["transaction_id"], s_.get("receipt_id"))].append(s_)
    user_split = {s_["transaction_id"] for s_ in splits if s_.get("source") != "receipt"}
    linked = [ln for ln in links if ln["state"] == "linked" and (ln["receipt_id"] not in recs or receipt_counts(recs[ln["receipt_id"]]))]
    off = checked = 0
    for ln in linked:
        tid, rid = ln["transaction_id"], ln["receipt_id"]
        bank = bank_amounts.get(tid)
        if bank is None:
            continue
        checked += 1
        r = recs.get(rid)
        if r is None:
            off += 1
            continue
        rows = rows_by.get((tid, rid), [])
        bad = r.get("lines_cents") != r.get("total_cents")
        if rows:
            bad |= not 2 <= len(rows) <= 12 or any(int(x["amount_cents"]) <= 0 for x in rows) \
                or sum(int(x["amount_cents"]) for x in rows) != abs(bank) or bool(ln.get("category"))
        elif ln.get("category"):
            bad |= abs(bank) != r.get("total_cents")
        else:
            bad |= not (r.get("kept") or tid in user_split)
        off += bad
    owned = {(ln["transaction_id"], ln["receipt_id"]) for ln in linked}
    stray = sum(1 for k in rows_by if k not in owned and k[0] in bank_amounts)
    out.append({"id": "receipts_add_up", "label": "Receipts add up", "ok": off == 0 and stray == 0,
                "detail": f"{checked} linked receipts, {off} not adding up, {stray} receipt splits without their receipt",
                "basis": "a linked receipt's lines equal its total, and the split it wrote (as stored) adds up to the bank's amount for that charge"})

    per_r: dict[int, int] = defaultdict(int)
    per_t: dict[str, int] = defaultdict(int)
    for ln in links:
        if ln["state"] in LIVE_LINKS and receipt_counts(recs.get(ln["receipt_id"]) or {}):
            per_r[ln["receipt_id"]] += 1
            per_t[ln["transaction_id"]] += 1
    many_t = sum(1 for n in per_r.values() if n > 1)
    many_r = sum(1 for n in per_t.values() if n > 1)
    out.append({"id": "receipt_one_charge", "label": "One receipt, one charge", "ok": many_t == 0 and many_r == 0,
                "detail": f"{len(per_r)} receipts matched or waiting, {many_t} on more than one charge, {many_r} charges with more than one receipt",
                "basis": "a receipt pays for one charge, and a charge is explained by one receipt"})

    orphan_links = sum(1 for ln in links if ln["transaction_id"] not in bank_amounts)
    orphan_splits = len({s_["transaction_id"] for s_ in mine if s_["transaction_id"] not in bank_amounts})
    user_orphans = len({t for t in user_split if t not in bank_amounts})
    out.append({"id": "receipt_orphans", "label": "No orphan receipt links", "ok": orphan_links == 0 and orphan_splits == 0,
                "detail": f"{len(links)} receipt links, {orphan_links} on a vanished charge, {orphan_splits} receipt splits on a vanished charge; "
                          f"notes: {user_orphans} of your own splits on a vanished charge",
                "basis": "every receipt link and receipt split points at a transaction the bank still has (the twin finder moves them)"})

    seen: dict[str, int] = defaultdict(int)
    for rid, r in recs.items():
        if not receipt_counts(r):
            continue
        for k in {r.get("identity_key")} | {f"alias:{a}" for a in (r.get("aliases") or [])}:
            if k:
                seen[k] += 1
    twice = sum(1 for n in seen.values() if n > 1)
    counting = sum(1 for r in recs.values() if receipt_counts(r))
    out.append({"id": "receipt_once", "label": "No receipt counted twice", "ok": twice == 0,
                "detail": f"{counting} counting receipts, {twice} identity keys or aliases on more than one",
                "basis": "a re-snapped or e-mailed copy of a purchase is a duplicate of the first receipt, never a second one"})
    return out
