from __future__ import annotations

import re
import statistics
from datetime import date, timedelta

from . import engine, planner

PAY_WORDS = {"payroll", "salary", "wages", "wage", "adp", "gusto", "paychex", "trinet", "justworks", "rippling", "paylocity", "paycom",
             "dayforce", "ceridian", "insperity", "dir dep", "direct dep", "direct deposit"}
NOT_PAY_WORDS = {"transfer", "tfr", "trf", "xfer", "zelle", "venmo", "cash app", "cashapp", "paypal", "apple cash", "payment received",
                 "refund", "return", "reversal", "interest", "dividend", "atm", "mobile", "edeposit", "branch", "cashback", "rewards",
                 "tax ref", "irs"}
CADENCES = ("weekly", "biweekly", "monthly")
PICK_CADENCES = ("weekly", "biweekly", "semimonthly", "monthly")
PICK_DAYS = 120
PICK_LIMIT = 100
PICK_SKIP = {"transfer.own", "transfer.card_payment"}
STEADY_SHARE = 0.25
STEADY_LAST = 6
INCOME_CATEGORY = "income.pay"


def _words(text: str) -> set[str]:
    toks = re.findall(r"[a-z0-9]+", (text or "").lower())
    return set(toks) | {f"{a} {b}" for a, b in zip(toks, toks[1:])}


def _text(t: dict) -> str:
    return f"{t.get('merchant') or ''} {t.get('name') or ''} {t.get('merchant_name') or ''}"


def _maybe_pay(t: dict) -> bool:
    role = engine.role_of(t)
    return role in ("income", "unsorted") or t.get("category") == "transfer"


def _as_pay(items: list[dict]) -> list[dict]:
    return [dict(t, category=INCOME_CATEGORY, role="income") for t in items]


def _oldest_first(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda t: (t["date"], t["transaction_id"]))


def offer(key: str, items: list[dict], as_of: date, cadence: str, chosen: bool = False) -> dict | None:
    """The paycheck these deposits (oldest first) make: who pays, how often, the usual amount and the next payday.

    cadence is the rhythm found in them; with chosen=True it is the one the user picked and is taken as given."""
    dates = [engine._parse(t["date"]) for t in items]
    if chosen:
        cad, days = cadence, ([15, 31] if cadence == "semimonthly" else [])
    else:
        cad, days = planner.pay_cadence(dates, cadence)
    last = dates[-1]
    nxt = engine._first_on_or_after(last, cad, days, max(last, as_of) + timedelta(days=1))
    if nxt is None:
        return None
    if cad in engine.ROLL_BACK_CADENCES:
        nxt = engine.prior_business_day(nxt)
    amts = [t["amount_cents"] for t in items[-8:]]
    typical = int(statistics.median(amts))
    approx = len(amts) < 2 or abs(amts[-1] - amts[-2]) > 100
    latest = items[-1]
    return {"merchant_key": key, "series_key": f"{key}|in", "label": planner.pay_label(latest["merchant"], latest),
            "cadence": planner._cadence_text(cad, days), "next": nxt.isoformat(), "last": last.isoformat(), "amount_cents": typical,
            "approx": approx, "count": len(items), "first": dates[0].isoformat(),
            "deposits": [{"date": t["date"][:10], "amount_cents": t["amount_cents"]} for t in reversed(items[-STEADY_LAST:])],
            "basis": f"{len(items)} deposits since {dates[0].isoformat()}, {cad}; the amount is the median of the last {len(amts)}"}


def pickable(t: dict) -> bool:
    """A deposit the user might tick as a paycheck: money in, settled and whole, not a move between their own accounts or a card payment."""
    return (t["amount_cents"] > 0 and not t.get("pending") and not t.get("split_of") and t.get("category") not in PICK_SKIP
            and engine.role_of(t) in ("income", "unsorted", "transfer"))


def picks(txns: list[dict], as_of: date, ids: list[str], cadence: str | None = None) -> dict:
    """Recent deposits, newest first, to tick the paychecks among; and the paycheck the ticked ones make.

    The rhythm, amount and next payday come from the ticked deposits by the same offer() the detector uses. When they
    show no clear rhythm the user picks one (cadence, used only then) and the amount still comes from them."""
    can = [t for t in txns if pickable(t)]
    since = (as_of - timedelta(days=PICK_DAYS)).isoformat()
    recent = _oldest_first([t for t in can if t["date"][:10] >= since])[::-1][:PICK_LIMIT]
    rows = [{"id": t["transaction_id"], "date": t["date"][:10], "amount_cents": t["amount_cents"], "label": planner.pay_label(t["merchant"], t),
             "merchant_key": t["merchant_key"]} for t in recent]
    want = set(ids)
    got = _oldest_first([t for t in can if t["transaction_id"] in want])
    if not got:
        return {"deposits": rows, "pick": None}
    keys = {t["merchant_key"] for t in got}
    if len(keys) > 1:
        return {"deposits": rows, "pick": {"payers": len(keys), "rhythm": False, "offer": None, "label": None, "amount_cents": None}}
    key = got[0]["merchant_key"]
    s = engine._series(key, True, _as_pay(got), [], as_of, 2)
    rhythm = bool(s) and s["cadence"] in CADENCES
    if rhythm:
        o = offer(key, got, as_of, s["cadence"])
    else:
        o = offer(key, got, as_of, cadence, chosen=True) if cadence in PICK_CADENCES else None
    latest = got[-1]
    return {"deposits": rows, "pick": {"payers": 1, "rhythm": rhythm, "offer": o, "label": planner.pay_label(latest["merchant"], latest),
                                       "amount_cents": int(statistics.median(t["amount_cents"] for t in got[-8:]))}}


def suggest(txns: list[dict], as_of: date, skip: set[str] | None = None) -> list[dict]:
    """Deposits that look like a paycheck: one payer, a regular payday, a steady amount, still coming.

    Each one is what the planner will show once the user says yes: the deposits become income.pay, the
    engine finds them as a recurring income and pay_series reads them the same way it reads any paycheck."""
    skip = skip or set()
    groups: dict[str, list[dict]] = {}
    for t in txns:
        if t["amount_cents"] > 0 and not t.get("pending") and not t.get("split_of"):
            groups.setdefault(t["merchant_key"], []).append(t)
    out = []
    for key, items in groups.items():
        if f"{key}|in" in skip:
            continue
        items = sorted(items, key=lambda t: t["date"])
        latest = items[-1]
        words = _words(_text(latest))
        payroll = bool(words & PAY_WORDS)
        if not _maybe_pay(latest) or (words & NOT_PAY_WORDS and not payroll):
            continue
        s = engine._series(key, True, _as_pay(items), [], as_of, 3)
        if not s or not s["active"] or s["cadence"] not in CADENCES or s["typical_cents"] < planner.PAY_FLOOR_CENTS:
            continue
        recent = [t["amount_cents"] for t in items[-STEADY_LAST:]]
        mid = statistics.median(recent)
        steady = sum(1 for a in recent if abs(a - mid) <= STEADY_SHARE * mid)
        if not payroll and 3 * steady < 2 * len(recent):
            continue
        o = offer(key, items, as_of, s["cadence"])
        if o is not None:
            out.append(dict(o, payroll_words=payroll))
    out.sort(key=lambda p: (not p["payroll_words"], -p["amount_cents"], p["merchant_key"]))
    return out
