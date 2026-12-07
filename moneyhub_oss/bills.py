from __future__ import annotations

import re
from datetime import date, timedelta

_STOP = {"the", "and", "of", "card", "bill", "inc", "llc", "co", "com", "payment", "pmt", "insurance", "internet", "water", "electricity", "electric", "car", "auto"}


def parse_list(text: str) -> list[dict]:
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2:
            continue
        day = int(parts[0]) if parts[0].isdigit() else None
        label = parts[1]
        amt = None
        approx = False
        if len(parts) > 2 and parts[2]:
            a = parts[2].replace("$", "").replace(",", "")
            approx = "~" in a or "about" in a.lower()
            m = re.search(r"\d+(\.\d+)?", a)
            amt = int(round(float(m.group(0)) * 100)) if m else None
        out.append({"due_day": day, "label": label, "amount_cents": amt, "variable": approx, "note": parts[3] if len(parts) > 3 else None})
    return out


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) >= 3 and w not in _STOP}


def match_bill(bill: dict, series: list[dict], merchant_text: dict[str, str]) -> tuple[dict | None, str]:
    if (bill.get("paid_from") or "") in ("card", "elsewhere"):
        return None, "none"
    toks = _tokens(bill["label"])
    cands = [s for s in series if s["kind"] in ("bill", "subscription", "debt_payment")]
    best, best_score = None, (0,)
    amt = bill.get("amount_cents")
    for s in cands:
        text = merchant_text.get(s["merchant_key"], "") + " " + s["merchant_key"]
        st = _tokens(text)
        overlap = len(toks & st)
        if not overlap:
            overlap = sum(1 for t in toks for w in st if (w.startswith(t) or t.startswith(w)) and min(len(t), len(w)) >= 4)
        if not overlap:
            continue
        score = (overlap, 1 if s["active"] else 0, -abs(s["typical_cents"] - amt) if amt else 0)
        if score > best_score:
            best, best_score = s, score
    if best:
        return best, "name"
    if bill.get("amount_cents") and bill.get("due_day"):
        for s in cands:
            if s.get("due_day") is None or not s["active"]:
                continue
            amt_ok = abs(s["typical_cents"] - bill["amount_cents"]) <= max(200, 0.1 * bill["amount_cents"])
            day_diff = min(abs(s["due_day"] - bill["due_day"]), 31 - abs(s["due_day"] - bill["due_day"]))
            if amt_ok and day_diff <= 3:
                return s, "amount+day"
    return None, "none"


def reconcile_bills(bill_rows: list[dict], series: list[dict], merchant_text: dict[str, str]) -> dict:
    by_key = {s["series_key"]: s for s in series}
    out = []
    matched_keys = {b["series_key"] for b in bill_rows if b.get("series_key") in by_key and by_key[b["series_key"]]["active"]}
    keyed_claim, keyed_taken = {}, set()
    for b in bill_rows:
        if b.get("match_key") and not b.get("series_key") and is_keyed(b):
            s = series_for_key(b["match_key"], [x for x in series if x["series_key"] not in keyed_taken], b.get("amount_cents"))
            if s:
                keyed_claim[id(b)] = s
                keyed_taken.add(s["series_key"])
    for b in bill_rows:
        s = by_key.get(b.get("series_key")) if b.get("series_key") else None
        if s is None and not b.get("series_key") and b.get("match_key"):
            s = keyed_claim.get(id(b)) if is_keyed(b) else series_for_key(b["match_key"], [x for x in series if x["series_key"] not in matched_keys], b.get("amount_cents"))
            how = "key" if s else "none"
        elif s is None and not b.get("series_key"):
            s, how = match_bill(b, series, merchant_text)
            if how == "amount+day" and is_keyed(b):
                s, how = None, "none"
        else:
            how = "stored" if s else "stale"
        if s is not None and not s["active"]:
            nxt = successor(s, series, matched_keys)
            if nxt:
                s, how = nxt, "moved"
            else:
                row = dict(b)
                row["keyed"] = is_keyed(b)
                row.update({"matched": False, "how": "stopped", "stale": True, "estimate": True, "next_expected": None,
                            "merchant": s["merchant"], "merchant_key": s["merchant_key"], "last_seen": s["last_seen"],
                            "category": s["category"], "basis": f"the bank has not shown it since {s['last_seen']}"})
                out.append(row)
                continue
        row = dict(b)
        row["keyed"] = is_keyed(b)
        if s:
            matched_keys.add(s["series_key"])
            row.update({"matched": True, "how": how, "series_key": s["series_key"], "merchant": s["merchant"], "merchant_key": s["merchant_key"],
                        "real_due_day": s.get("due_day"), "real_amount_cents": s["typical_cents"], "real_variable": s["variable"],
                        "next_expected": s["next_expected"], "late": s.get("late"), "occurrences": s["occurrences"], "cadence": s["cadence"],
                        "category": s["category"], "estimate": False,
                        "basis": f"{s['occurrences']} charges; typical amount is their median; due day is the median posting day"})
            if how == "moved":
                row["note_auto"] = f"moved: the old charge stopped; now {s['merchant']} since {s['first_seen']}"
            if b.get("due_day") and s.get("due_day") and abs(b["due_day"] - s["due_day"]) > 2:
                row["note_auto"] = f"your list says day {b['due_day']}; the bank shows day {s['due_day']}"
            if b.get("amount_cents") and abs(b["amount_cents"] - s["typical_cents"]) > max(300, 0.15 * b["amount_cents"]):
                row["note_auto"] = (row.get("note_auto") + "; " if row.get("note_auto") else "") + "your amount differs from the typical charge"
        else:
            row.update({"matched": False, "how": how, "estimate": True, "next_expected": None,
                        "basis": "from your list only; no matching charge in the bank data" + (" (paid " + b["paid_from"] + ")" if b.get("paid_from") else "")})
        out.append(row)
    unlisted = [s for s in series if s["kind"] in ("bill", "subscription", "debt_payment") and s["active"] and s["series_key"] not in matched_keys]
    unmatched = [r for r in out if not r["matched"] and r.get("active", 1)]
    return {"bills": out, "unlisted_series": unlisted, "unmatched_bills": unmatched}


def successor(old: dict, series: list[dict], taken: set[str]) -> dict | None:
    best = None
    for s in series:
        if not s["active"] or s["series_key"] in taken or s["category"] != old["category"] or s["kind"] not in ("bill", "subscription", "debt_payment"):
            continue
        if abs(s["typical_cents"] - old["typical_cents"]) > 0.2 * old["typical_cents"]:
            continue
        if s["last_seen"] <= old["last_seen"]:
            continue
        if best is None or s["occurrences"] > best["occurrences"]:
            best = s
    return best


def confirm_paydays(recurring: list[dict], hint: dict | None, as_of: date) -> dict:
    incomes = [r for r in recurring if r["kind"] == "income" and r["active"]]
    out = {"source": None, "cadence": None, "next": None, "confirmed": False, "basis": "no regular deposit found"}
    if incomes:
        main = max(incomes, key=lambda r: r["typical_cents"])
        out.update({"source": "deposits", "cadence": main["cadence"], "next": main["next_expected"], "weekday": main.get("weekday"),
                    "basis": f"{main['occurrences']} deposits, {main['cadence']}, last {main['last_seen']}"})
        if hint and hint.get("anchor") and hint.get("cadence") == main["cadence"] and main["cadence"] in ("weekly", "biweekly"):
            step = 7 if main["cadence"] == "weekly" else 14
            a = date.fromisoformat(hint["anchor"])
            last = date.fromisoformat(main["last_seen"])
            out["confirmed"] = abs((last - a).days) % step <= 1
            out["basis"] += "; matches your calendar" if out["confirmed"] else "; your calendar's paydays differ from the deposits"
    elif hint and hint.get("anchor"):
        a = date.fromisoformat(hint["anchor"])
        step = {"weekly": 7, "biweekly": 14}.get(hint.get("cadence"), 14)
        while a < as_of:
            a += timedelta(days=step)
        out.update({"source": "calendar", "cadence": hint.get("cadence"), "next": a.isoformat(), "basis": "from your calendar only (estimate)"})
    return out


KEYED_CADENCES = ("weekly", "biweekly", "monthly", "quarterly", "yearly")
KEYED_STATES = ("confirmed", "suggested", "declined")
KEYED_KINDS = ("subscription", "bill")
_MONTHS = {"monthly": 1, "quarterly": 3, "yearly": 12}
_PAY_TOL = {"weekly": 2, "biweekly": 3, "monthly": 5, "quarterly": 10, "yearly": 20}


def is_keyed(b: dict) -> bool:
    return bool(b.get("kind") or b.get("next_date") or b.get("cadence"))


def cadence_of(b: dict) -> str:
    return b.get("cadence") if b.get("cadence") in KEYED_CADENCES else "monthly"


def nth(anchor: date, cadence: str, k: int) -> date:
    from .engine import _add_months
    if cadence == "weekly":
        return anchor + timedelta(days=7 * k)
    if cadence == "biweekly":
        return anchor + timedelta(days=14 * k)
    return _add_months(anchor, _MONTHS[cadence] * k)


def _anchor(b: dict, as_of: date) -> date | None:
    if b.get("next_date"):
        try:
            return date.fromisoformat(b["next_date"][:10])
        except ValueError:
            return None
    if b.get("due_day"):
        from .engine import next_due
        return next_due(int(b["due_day"]), as_of)
    return None


def _first_k(anchor: date, cadence: str, day: date) -> int:
    span = {"weekly": 7, "biweekly": 14, "monthly": 30.44, "quarterly": 91.3, "yearly": 365.25}[cadence]
    k = int((day - anchor).days // span) - 1
    while nth(anchor, cadence, k) < day:
        k += 1
    while nth(anchor, cadence, k - 1) >= day:
        k -= 1
    return k


def occurrences(b: dict, start: date, end: date, as_of: date) -> list[date]:
    anchor = _anchor(b, as_of)
    if anchor is None or end < start:
        return []
    cad = cadence_of(b)
    stop = min(end, date.fromisoformat(b["ends_on"][:10])) if b.get("ends_on") else end
    out, k = [], _first_k(anchor, cad, start)
    while True:
        d = nth(anchor, cad, k)
        if d > stop:
            return out
        out.append(d)
        k += 1


def _charges_for(b: dict, txns: list[dict], merchant_text: dict[str, str]) -> list[dict]:
    key = b.get("match_key")
    if key:
        return [t for t in txns if t["amount_cents"] < 0 and t["merchant_key"] == key]
    toks = _tokens(b.get("label") or "")
    if not toks:
        return []
    keys = {k for k, text in merchant_text.items() if toks & _tokens(text + " " + k)}
    return [t for t in txns if t["amount_cents"] < 0 and t["merchant_key"] in keys]


def keyed_status(b: dict, txns: list[dict], merchant_text: dict[str, str], as_of: date) -> dict:
    anchor = _anchor(b, as_of)
    out = {"next_expected": None, "late": False, "last_charge": None, "paid_cycles": 0, "ended": False}
    if anchor is None:
        return out
    cad = cadence_of(b)
    tol = _PAY_TOL[cad]
    charges = sorted(_charges_for(b, txns, merchant_text), key=lambda t: t["date"])
    if charges:
        out["last_charge"] = charges[-1]["date"][:10]
    amt = b.get("amount_cents") or 0
    used: set[str] = set()
    k = _first_k(anchor, cad, as_of - timedelta(days=tol))
    for _ in range(60):
        d = nth(anchor, cad, k)
        if b.get("ends_on") and d.isoformat() > b["ends_on"][:10]:
            out["ended"] = True
            return out
        hit = next((t for t in charges if t["transaction_id"] not in used and -t["amount_cents"] * 2 >= amt
                    and d - timedelta(days=7) <= date.fromisoformat(t["date"][:10]) <= min(as_of, d + timedelta(days=tol))), None)
        if hit is None:
            out["next_expected"] = d.isoformat()
            out["late"] = d < as_of
            return out
        used.add(hit["transaction_id"])
        out["paid_cycles"] += 1
        k += 1
    return out


def series_for_key(key: str | None, series: list[dict], amount: int | None) -> dict | None:
    if not key:
        return None
    cands = [s for s in series if s["merchant_key"] == key and s["active"] and s["kind"] in ("bill", "subscription", "debt_payment")]
    if not cands:
        return None
    return min(cands, key=lambda s: abs(s["typical_cents"] - (amount or s["typical_cents"])))


def apply_keyed(recon: dict, series: list[dict], txns: list[dict], merchant_text: dict[str, str], as_of: date) -> None:
    by_key = {s["series_key"]: s for s in series}
    for row in recon["bills"]:
        if not row.get("keyed"):
            continue
        row["cadence"] = row.get("cadence") or cadence_of(row)
        amt = row.get("amount_cents")
        s = by_key.get(row.get("series_key")) if row.get("matched") else None
        if s is not None:
            s["keyed_bill_id"] = row["id"]
            if amt:
                s.setdefault("detected_typical_cents", s["typical_cents"])
                s["typical_cents"] = amt
                s["yearly_cents"] = amt * {"weekly": 52, "biweekly": 26, "monthly": 12, "quarterly": 4, "yearly": 1}[s["cadence"]]
                row["real_amount_cents"] = amt
            if row.get("kind") in KEYED_KINDS:
                s.setdefault("detected_kind", s["kind"])
                s["kind"] = row["kind"]
            if row.get("ends_on"):
                s["ends_on"] = row["ends_on"][:10]
                if s.get("next_expected") and s["next_expected"] > s["ends_on"]:
                    s["next_expected"], s["late"] = None, False
                    s["ended"] = True
            s["tags"] = row.get("tags")
            row["next_expected"], row["ended"] = s.get("next_expected"), bool(s.get("ended"))
            row["basis"] = "your amount; the bank's charges set the dates" + (f"; ends {row['ends_on'][:10]}" if row.get("ends_on") else "")
            continue
        st = keyed_status(row, txns, merchant_text, as_of)
        row.update(next_expected=st["next_expected"], late=st["late"], last_charge=st["last_charge"], ended=st["ended"],
                   paid_cycles=st["paid_cycles"], estimate=False if st["last_charge"] else True,
                   basis=("your amount and dates" + ("; its last charge posted " + st["last_charge"] if st["last_charge"] else "; no charge seen in the bank data yet")
                          + (f"; ends {row['ends_on'][:10]}" if row.get("ends_on") else "")))
        if st["ended"] and row in recon["unmatched_bills"]:
            recon["unmatched_bills"].remove(row)
