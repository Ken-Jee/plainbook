from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, timedelta

from . import engine

FIELDS = engine.RULE_FIELDS
SCOPES = engine.RULE_SCOPES
BILL_KINDS = ("bill", "subscription", "debt_payment")
PAY_CADENCES = ("weekly", "biweekly", "semimonthly", "monthly", "dates")
BILL_CADENCES = ("weekly", "biweekly", "monthly", "quarterly", "yearly")
PAY_SOURCES = ("hand", "detected")
PAY_FLOOR_CENTS = 10000
DRIFT_SHARE, DRIFT_MIN_CENTS = 0.10, 300
LOPSIDED_SHARE = 0.70
LOPSIDED_MIN_CENTS = 10000
TIGHT_SHARE = 0.10
COLUMNS_MIN, COLUMNS_MAX = 4, 6
PAY_WINDOW_DAYS = 92
HORIZON_DAYS = 220
CARRY_SETTING = "planner_carry"


def bill_series(recurring: list[dict], listed: list[dict], as_of: date) -> list[dict]:
    out = []
    for r in recurring:
        if r.get("kind") not in BILL_KINDS or not r.get("active") or not engine.counts_as_due(r) or not r.get("next_expected"):
            continue
        unsure = (["variable"] if r.get("variable") else []) + (["few charges"] if (r.get("occurrences") or 0) < 3 else [])
        out.append({"key": r["series_key"], "label": r["merchant"], "kind": r["kind"], "cadence": r["cadence"], "next": r["next_expected"],
                    "amount_cents": r["typical_cents"], "late": bool(r.get("late")), "estimate": False, "uncertain": unsure,
                    "category": r.get("category"), "checking": True, "source": "detected", "account_id": r.get("account_id"),
                    "ends_on": r.get("ends_on"), "due_day": r.get("due_day"), "unpaid_since": r.get("unpaid_since"), "basis": f"typical of {r.get('occurrences', '?')} charges"})
    for b in listed:
        paid_elsewhere = (b.get("paid_from") or "") in ("card", "elsewhere")
        if b.get("keyed") and not b.get("matched"):
            if not b.get("active", 1) or b.get("ended") or not b.get("next_expected"):
                continue
            unsure = (["estimate"] if b.get("estimate") else []) + (["few charges"] if (b.get("paid_cycles") or 0) < 3 else [])
            # a charge up to a week before a due date paid that one
            since = (engine._parse(b["last_charge"]) + timedelta(days=8)).isoformat() if b.get("last_charge") else ""
            day = b["next_date"][8:10] if b.get("next_date") else b.get("due_day")
            out.append({"key": f"bill:{b['id']}", "label": b["label"], "kind": b.get("kind") if b.get("kind") in BILL_KINDS else "bill",
                        "cadence": b.get("cadence") if b.get("cadence") in BILL_CADENCES else "monthly", "next": b["next_expected"],
                        "amount_cents": b.get("amount_cents"), "late": bool(b.get("late")), "estimate": bool(b.get("estimate")),
                        "uncertain": unsure, "category": b.get("category"), "checking": not paid_elsewhere, "source": "keyed", "due_day": day, "unpaid_since": since,
                        "bill_id": b.get("id"), "ends_on": b.get("ends_on"), "basis": b.get("basis") or "your amount and dates"})
            continue
        if not b.get("active", 1) or b.get("series_key") or b.get("keyed") or not b.get("due_day"):
            continue
        out.append({"key": f"bill:{b['id']}", "label": b["label"], "kind": "bill", "cadence": "monthly", "due_day": b["due_day"], "unpaid_since": "",
                    "next": engine.next_due(int(b["due_day"]), as_of).isoformat(), "amount_cents": b.get("amount_cents"), "late": False,
                    "estimate": True, "uncertain": ["estimate"], "category": b.get("category"), "checking": not paid_elsewhere,
                    "source": "listed", "bill_id": b.get("id"), "basis": "from your list; not seen in the bank data yet"})
    return out


DEPOSIT_WORDS = {"deposit", "deposits", "dep", "dir", "direct", "ach", "ppd"}


def pay_label(label: str | None, t: dict | None) -> str | None:
    """A payer's name read like a merchant: the bank's "Deposit - BRAMBLE BRAMBLE DEPOSIT" reads "Bramble".

    Only the name made from the bank's text is tidied; one the user typed (a rename or an edit) stays as typed."""
    if not label or not t or label != engine.clean_merchant(t.get("name"), t.get("merchant_name")):
        return label
    words: list[str] = []
    for w in label.split(" "):
        if w.lower() not in DEPOSIT_WORDS and not (words and words[-1].lower() == w.lower()):
            words.append(w)
    while words and words[0].lower() in engine._SMALL:
        words.pop(0)
    while words and words[-1].lower() in engine._SMALL:
        words.pop()
    return " ".join(words) or label


def _deposits(txns: list[dict], key: str) -> list[dict]:
    rows = [t for t in txns if t["merchant_key"] == key and t["amount_cents"] > 0 and not t.get("pending") and not t.get("split_of")]
    return sorted(rows, key=lambda t: t["date"])


def _month_days(ds: list[date], gaps: list[int], feb_end: bool) -> tuple[str, list[int]] | None:
    """Pay on two days of the month, or on one. feb_end also reads February's last working day, its 26th or 27th, as the month's end."""
    days = sorted(31 if d.day >= 28 or (feb_end and d == engine.prior_business_day(engine.on_day(d, 31))) else d.day for d in ds)
    clusters: list[list[int]] = []
    for d in days:
        if clusters and d - clusters[-1][-1] <= 3:
            clusters[-1].append(d)
        else:
            clusters.append([d])
    if len(clusters) >= 2 and clusters[0][0] + 31 - clusters[-1][-1] <= 3 and clusters[-1][-1] == 31:
        clusters[0] = clusters.pop() + clusters[0]
    if len(clusters) == 2 and all(9 <= g <= 21 for g in gaps):
        def nominal(c: list[int]) -> int:
            low = [x for x in c if x <= 3]
            if low and 31 in c:
                return 1 if len(low) >= c.count(31) else 31
            return max(c)
        pair = sorted(nominal(c) for c in clusters)
        return "semimonthly", pair
    if len(clusters) == 1 and all(25 <= g <= 35 for g in gaps):
        return "monthly", []
    return None


def _paid_on(d: date, days: list[int]) -> bool:
    """d is one of those days of the month, or the working day before it."""
    return any(d == engine.prior_business_day(engine.on_day(m, n)) for m in (d, d + timedelta(days=4)) for n in days)


def pay_cadence(dates: list[date], detected: str | None = None) -> tuple[str, list[int]]:
    ds = sorted(set(dates))
    if len(ds) >= 3:
        gaps = [(b - a).days for a, b in zip(ds, ds[1:])]
        found = _month_days(ds, gaps, False) or _month_days(ds, gaps, True)
        if all(abs(g - 14) <= 1 for g in gaps):
            # Every two weeks never walks off its 14 days: a holiday moves one payday by a day. The 15th and the last day do, slowly.
            off = [(d - ds[0]).days - 14 * i for i, d in enumerate(ds)]
            walk = max(off) - min(off)
            if walk == 0 or walk == 1 and not (found and off[0] != off[-1] and all(_paid_on(d, found[1]) for d in ds)):
                return "biweekly", []
        if all(abs(g - 7) <= 1 for g in gaps):
            return "weekly", []
        if found:
            return found
    return (detected if detected in PAY_CADENCES else "biweekly"), []


def _cadence_text(cad: str, days: list) -> str:
    if cad == "semimonthly":
        return f"semimonthly:{days[0]},{days[1]}"
    if cad == "dates":
        return "dates:" + ",".join(d if isinstance(d, str) else d.isoformat() for d in days)
    return cad


def _next_monthly(last: date, day: int, as_of: date) -> date:
    """The next monthly payday, on its usual day of the month. When the last one was off that day the later date wins: bills stay held until then."""
    due = engine.due_near(last, day)
    usual = engine._first_on_or_after(date(2000, 1, day), "monthly", [], max(due, as_of) + timedelta(days=1))
    return usual if last <= due and engine.lands(last, due) else max(usual, engine._first_on_or_after(last, "monthly", [], max(last, as_of) + timedelta(days=1)))


def pay_series(recurring: list[dict], txns: list[dict], rows: list[dict], hint: dict | None, as_of: date) -> dict:
    words = {r["series_key"]: r for r in rows if r.get("source") == "detected" and r.get("series_key")}
    found = []
    incomes = [r for r in recurring if r.get("kind") == "income" and r.get("active") and r.get("next_expected")]
    main = max((r for r in incomes if r["typical_cents"] >= PAY_FLOOR_CENTS), key=lambda r: r["typical_cents"], default=None)
    for r in incomes:
        deps = _deposits(txns, r["merchant_key"])
        dates = [engine._parse(t["date"]) for t in deps]
        cad, days = pay_cadence(dates, r.get("cadence"))
        word = words.get(r["series_key"])
        on = bool(word["active"]) if word else (r is main)
        last = dates[-1] if dates else engine._parse(r["last_seen"])
        anchor = last
        day = engine.usual_day(dates, cad, pay=True) if dates and cad == "monthly" else None
        if cad == "semimonthly":  # a payday paid a few days early is still that payday, not one before the next
            nxt = engine._first_on_or_after(last, cad, days, max(last + timedelta(days=4), as_of) + timedelta(days=1))
        elif day:
            nxt = _next_monthly(last, day, as_of)
        elif cad in ("weekly", "biweekly", "monthly"):
            nxt = engine._first_on_or_after(anchor, cad, [], max(last, as_of) + timedelta(days=1))
        else:
            nxt = engine._parse(r["next_expected"])
        amts = [t["amount_cents"] for t in deps[-8:]] or [r["typical_cents"]]
        typical = int(statistics.median(amts))
        approx = len(amts) < 2 or abs(amts[-1] - amts[-2]) > 100
        found.append({"key": r["series_key"], "label": pay_label(r["merchant"], deps[-1] if deps else None), "kind": "pay", "cadence": _cadence_text(cad, days), "next": nxt.isoformat(),
                      "last": last.isoformat(), "amount_cents": typical, "approx": approx, "source": "detected", "active": on,
                      "default": r is main, "due_day": day, "deposits": len(deps), "pay_id": word["id"] if word else None,
                      "basis": f"{len(deps)} deposits, {cad}, last {last.isoformat()}" + ("; amounts vary, shown ≈" if approx else "")})
    for row in rows:
        if row.get("source") != "hand":
            continue
        cad = row["cadence"]
        days = [d for d in (row.get("days") or "").split(",") if d]
        text = _cadence_text(cad, days) if cad in ("semimonthly", "dates") else cad
        parsed = engine.parse_cadence(text)
        if parsed is None:
            continue
        anchor = engine._parse(row["anchor_date"]) if row.get("anchor_date") else as_of
        nxt = engine._first_on_or_after(anchor, parsed[0], parsed[1], max(anchor, as_of + timedelta(days=1)))
        prev = _prev_payday(anchor, parsed[0], parsed[1], as_of)
        found.append({"key": f"pay:{row['id']}", "label": row["label"], "kind": "pay", "cadence": text,
                      "next": nxt.isoformat() if nxt else None, "last": prev.isoformat() if prev else None,
                      "amount_cents": row.get("amount_cents"), "approx": True, "source": "hand", "active": bool(row.get("active")),
                      "default": False, "due_day": anchor.day, "pay_id": row["id"], "basis": "your paycheck, entered by hand (≈ until two deposits match it)"})
    active = [p for p in found if p["active"] and p.get("next")]
    calendar = None
    if not active and hint and hint.get("anchor") and hint.get("cadence") in ("weekly", "biweekly"):
        a = engine._parse(hint["anchor"])
        nxt = engine._first_on_or_after(a, hint["cadence"], [], as_of + timedelta(days=1))
        prev = _prev_payday(a, hint["cadence"], [], as_of)
        calendar = {"key": "pay:calendar", "label": "Payday (your calendar)", "kind": "pay", "cadence": hint["cadence"], "next": nxt.isoformat(),
                    "last": prev.isoformat() if prev else None, "amount_cents": None, "approx": True,
                    "source": "calendar", "active": True, "default": True, "pay_id": None, "basis": "from your calendar only (estimate)"}
        active = [calendar]
    return {"series": found + ([calendar] if calendar else []), "active": active, "needs_pay": not any(p["source"] != "calendar" for p in active)}


def _prev_payday(anchor: date, cad: str, days: list, as_of: date) -> date | None:
    t = as_of - timedelta(days=40)
    prev = None
    roll = cad in engine.ROLL_BACK_CADENCES
    for _ in range(12):
        c = engine._first_on_or_after(anchor, cad, days, t)
        if c is None or c > as_of + timedelta(days=2 if roll else 0):
            break
        paid = engine.prior_business_day(c) if roll else c
        if paid <= as_of and (c >= anchor or cad in ("semimonthly", "dates")):
            prev = paid
        t = c + timedelta(days=1)
    return prev


def paydays(proj: dict, pays: list[dict], as_of: date) -> list[dict]:
    keys = {p["key"]: p for p in pays}
    by_day: dict[str, dict] = {}
    for o in proj["occurrences"]:
        if o["key"] not in keys or o["date"] <= as_of.isoformat():
            continue
        p = keys[o["key"]]
        d = by_day.setdefault(o["date"], {"date": o["date"], "pay_cents": 0, "pay_known": True, "approx": False, "series": [], "rules": []})
        if o.get("amount_cents") is None:
            d["pay_known"] = False
        else:
            d["pay_cents"] += int(o["amount_cents"])
        d["approx"] = d["approx"] or bool(p.get("approx")) or bool(o.get("estimate"))
        d["series"].append(o["key"])
        d["rules"] += o.get("rules") or []
    return [by_day[k] for k in sorted(by_day)]


def column_count(days: list[dict], as_of: date) -> int:
    near = sum(1 for d in days if d["date"] <= (as_of + timedelta(days=PAY_WINDOW_DAYS)).isoformat())
    return max(0, min(len(days) - 1, max(COLUMNS_MIN, min(COLUMNS_MAX, near))))


def assign(proj: dict, days: list[dict], as_of: date, n: int) -> None:
    cols = [d["date"] for d in days[:n]]
    end = days[n]["date"] if len(days) > n else None

    def default(d: str) -> int | None:
        if end is not None and d >= end:
            return None
        if not cols or d < cols[0]:
            return 0
        return max(i for i, c in enumerate(cols) if c <= d) + 1

    for o in proj["occurrences"]:
        if o.get("kind") not in BILL_KINDS:
            continue
        idx = default(o["date"])
        v = o.get("paycheck")
        if v == "paid":
            idx = 0
        elif v and v.lstrip("+-").isdigit() and idx is not None:
            idx = max(0, min(len(cols), idx + int(v)))
        elif v:
            try:
                target = engine._parse(v).isoformat()
                idx = 0 if (not cols or target < cols[0]) else max(i for i, c in enumerate(cols) if c <= target) + 1
            except ValueError:
                pass
        o["column"] = None if idx is None else ("current" if idx == 0 else cols[idx - 1])


def _row(o: dict) -> dict:
    return {"key": o["key"], "label": o.get("label"), "date": o["date"], "orig_date": o["orig_date"], "amount_cents": o.get("amount_cents"),
            "kind": o.get("kind"), "estimate": bool(o.get("estimate")), "late": bool(o.get("late")), "uncertain": list(o.get("uncertain") or []),
            "paycheck": o.get("paycheck"), "paid_early": bool(o.get("paid_early")), "rules": list(o.get("rules") or []),
            "category": o.get("category"), "source": o.get("source"), "bill_id": o.get("bill_id"), "cadence": o.get("cadence")}


def _state(start: int, left: int) -> str:
    if left < 0:
        return "short"
    if start > 0 and left < TIGHT_SHARE * start:
        return "tight"
    return "covered"


def forecast(proj: dict, days: list[dict], safe: dict, n: int, carry: bool) -> dict:
    occ_by_col: dict[str, list[dict]] = defaultdict(list)
    for o in proj["occurrences"]:
        if o.get("column") and o.get("kind") in BILL_KINDS and o.get("checking", True):
            occ_by_col[o["column"]].append(o)
    current_occurrences = occ_by_col.get("current", [])
    if not days:
        counted = {(b.get("series_key") or f"bill:{b.get('bill_id')}", b.get("orig_date")) for b in safe.get("bills", [])}
        current_occurrences = [o for o in current_occurrences if (o["key"], o["orig_date"]) in counted]
    cur_rows = [_row(o) for o in current_occurrences]
    complete = safe.get("complete", True)
    prev_left = safe.get("known_safe_cents", safe["safe_cents"])
    current = {"until": days[0]["date"] if days else safe.get("until"), "now_cents": safe["available_cents"], "bills_cents": safe["bills_cents"],
               "safe_cents": safe["safe_cents"], "known_safe_cents": prev_left, "bills": cur_rows, "complete": complete,
               "account_ids": safe.get("account_ids", []), "excluded_account_ids": safe.get("excluded_account_ids", []),
               "state": _state(safe["available_cents"], prev_left) if complete else "incomplete",
               "unknown_bills_count": safe.get("unknown_bills_count", 0),
               "estimate": any(r["estimate"] or r["uncertain"] for r in cur_rows)}
    cols = []
    for k, d in enumerate(days[:n]):
        rows = [_row(o) for o in occ_by_col.get(d["date"], [])]
        bills = sum(r["amount_cents"] or 0 for r in rows)
        unknown = sum(r["amount_cents"] is None for r in rows)
        carry_in = prev_left if carry else 0
        start = (d["pay_cents"] if d["pay_known"] else 0) + carry_in
        left = start - bills
        carry_complete = not carry or complete
        complete = carry_complete and d["pay_known"] and not unknown
        cols.append({"payday": d["date"], "next_payday": days[k + 1]["date"] if len(days) > k + 1 else None, "pay_cents": d["pay_cents"] if d["pay_known"] else None,
                     "pay_known": d["pay_known"], "carry_in_cents": carry_in, "start_cents": start, "bills_cents": bills, "known_left_cents": left,
                     "complete": complete, "carry_complete": carry_complete, "unknown_bills_count": unknown, "left_cents": left if complete else None,
                     "state": _state(start, left) if complete else "incomplete", "short_cents": -left if left < 0 else 0, "bills": rows,
                     "estimate": d["approx"] or not d["pay_known"] or any(r["estimate"] or r["uncertain"] for r in rows),
                     "pay_series": d["series"], "pay_rules": d["rules"]})
        prev_left = left
    return {"current": current, "columns": cols}


def suggestion(cols: list[dict]) -> dict | None:
    if any(c.get("complete") is False for c in cols):
        return None
    for a, b in zip(cols, cols[1:]):
        total = a["bills_cents"] + b["bills_cents"]
        if total < LOPSIDED_MIN_CENTS or b["bills_cents"] <= LOPSIDED_SHARE * total:
            continue
        for r in sorted(b["bills"], key=lambda r: -r["amount_cents"]):
            if r.get("paycheck"):
                continue
            x = r["amount_cents"]
            if a["left_cents"] - x < 0 or max(a["bills_cents"] + x, b["bills_cents"] - x) >= b["bills_cents"]:
                continue
            one = {"series_key": r["key"], "field": "paycheck", "scope": "one", "from_date": r["orig_date"], "value": a["payday"]}
            fwd = {"series_key": r["key"], "field": "paycheck", "scope": "forward", "from_date": r["orig_date"], "value": "-1"}
            return {"key": r["key"], "label": r["label"], "amount_cents": x, "date": r["date"], "from_payday": b["payday"], "to_payday": a["payday"],
                    "rule_one": one, "rule_forward": fwd}
    return None


def last_charges(txns: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    for t in engine.merge_splits(txns):
        if t["amount_cents"] < 0 and not t.get("pending"):
            out[t["merchant_key"]].append(t)
    for v in out.values():
        v.sort(key=lambda t: t["date"])
    return out


def drift(recurring: list[dict], proj: dict, charges: dict[str, list[dict]], as_of: date) -> list[dict]:
    out = []
    nominal = {n: d + tol for n, d, tol in engine.CADENCES}
    for r in recurring:
        if r.get("kind") not in BILL_KINDS or not r.get("active") or r.get("variable") or not engine.counts_as_due(r):
            continue
        s = proj["series"].get(r["series_key"])
        if not s or s.get("forward_cents") is None:
            continue
        rows = charges.get(r["merchant_key"], [])
        if r.get("band"):
            typ = r.get("detected_typical_cents", r["typical_cents"])
            rows = [t for t in rows if abs(-t["amount_cents"] - typ) <= 0.12 * typ + 100]
        if not rows:
            continue
        last = rows[-1]
        if (as_of - engine._parse(last["date"])).days > nominal.get(r["cadence"], 35):
            continue
        charged, expected = -last["amount_cents"], int(s["forward_cents"])
        diff = abs(charged - expected)
        if diff < DRIFT_MIN_CENTS or diff < DRIFT_SHARE * expected:
            continue
        nxt = s.get("next")
        frm = nxt["orig_date"] if nxt else as_of.isoformat()
        out.append({"key": r["series_key"], "label": r["merchant"], "charged_cents": charged, "expected_cents": expected,
                    "charged_on": last["date"][:10], "transaction_id": last.get("transaction_id"),
                    "rule": {"series_key": r["series_key"], "field": "amount", "scope": "forward", "from_date": frm, "value": str(charged)}})
    return out


def mark_drift(proj: dict, drifts: list[dict]) -> None:
    keys = {d["key"] for d in drifts}
    for o in proj["occurrences"]:
        if o["key"] in keys and "drifted" not in o["uncertain"]:
            o["uncertain"].append("drifted")


def overlay(recurring: list[dict], listed: list[dict], proj: dict, as_of: date) -> None:
    for r in recurring:
        s = proj["series"].get(r.get("series_key"))
        if s is None:
            continue
        _apply(r, s, "typical_cents")
    for b in listed:
        s = proj["series"].get(f"bill:{b.get('id')}")
        if s is None:
            continue
        _apply(b, s, "amount_cents")


def _apply(row: dict, s: dict, amount_field: str) -> None:
    nxt = s["next"]
    row["next_expected"] = nxt["date"] if nxt else None
    row["next_cents"] = nxt["amount_cents"] if nxt else None
    row["next_orig_date"] = nxt["orig_date"] if nxt else None
    row["uncertain"] = list(nxt["uncertain"]) if nxt else []
    row["late"] = bool(nxt and nxt["late"])
    row["projected"] = True
    row["rules"] = s["rules"]
    if s.get("forward_cents") is not None and row.get(amount_field) != s["forward_cents"]:
        row.setdefault("detected_" + amount_field, row.get(amount_field))
        row[amount_field] = s["forward_cents"]
        if amount_field == "typical_cents" and row.get("cadence"):
            row["yearly_cents"] = s["forward_cents"] * {"weekly": 52, "biweekly": 26, "monthly": 12, "quarterly": 4, "yearly": 1}.get(row["cadence"], 12)


def _pay_view(p: dict, proj: dict, rule_rows: list[dict], as_of: date) -> dict:
    out = {k: p.get(k) for k in ("key", "label", "cadence", "next", "last", "amount_cents", "approx", "source", "active", "default",
                                 "pay_id", "basis", "deposits")}
    rs = [r for r in rule_rows if r["series_key"] == p["key"]]
    occ = [o for o in proj["occurrences"] if o["key"] == p["key"]]
    out["cadence_by_payday"] = {o["date"]: engine.cadence_in_force(p.get("cadence"), rs, engine._parse(o["orig_date"])) for o in occ}
    out["orig_by_payday"] = {o["date"]: o["orig_date"] for o in occ}
    out["cadence_in_force"] = out["cadence_by_payday"][occ[0]["date"]] if occ else engine.cadence_in_force(p.get("cadence"), rs, as_of)
    return out


def build(proj: dict, pay: dict, days: list[dict], safe: dict, drifts: list[dict], rule_rows: list[dict], as_of: date, carry: bool,
          n: int) -> dict:
    fc = forecast(proj, days, safe, n, carry)
    short = next(({"payday": c["payday"], "short_cents": c["short_cents"]} for c in fc["columns"] if c["state"] == "short"), None)
    if fc["current"]["state"] == "short":
        short = {"payday": None, "short_cents": -fc["current"]["safe_cents"]}
    last = max((p.get("last") for p in pay["active"] if p.get("last")), default=None)
    fc["current"]["from"] = last
    return {
        "as_of": as_of.isoformat(), "horizon": (as_of + timedelta(days=HORIZON_DAYS)).isoformat(), "carry": carry, "needs_pay": pay["needs_pay"],
        "pay": [_pay_view(p, proj, rule_rows, as_of) for p in pay["series"]],
        "current": fc["current"], "columns": fc["columns"], "short": short, "suggestion": suggestion(fc["columns"]),
        "drift": drifts,
        "rules": [{k: r.get(k) for k in ("id", "series_key", "field", "value", "scope", "from_date", "until_date", "created_at", "undone_at")}
                  for r in sorted(rule_rows, key=lambda r: -r["id"])[:100]],
        "unresolved_rules": len(proj["unresolved"]),
        "basis": "pay expected on each payday (≈ when deposits vary or you entered it) minus the bills due from that payday to the "
                 "day before the next one, with your moves; the first card is Safe to spend's own equation",
    }


def checks(proj: dict, plan: dict, safe: dict, recurring: list[dict]) -> list[dict]:
    out = [{"id": "rules", "label": "Your edits point at a real bill", "ok": not proj["unresolved"],
            "detail": f"{sum(len(s['rules']) for s in proj['series'].values())} rules on projected series, {len(proj['unresolved'])} pointing at none",
            "basis": "every active rule's series is a bill, subscription or paycheck the projection knows"}]
    bad_cols = 0
    prev = safe.get("known_safe_cents", safe["safe_cents"])
    for c in plan["columns"]:
        pay = c["pay_cents"] if c["pay_known"] else 0
        if (c["start_cents"] != pay + c["carry_in_cents"] or c["carry_in_cents"] != (prev if plan["carry"] else 0)
                or c["bills_cents"] != sum(r["amount_cents"] or 0 for r in c["bills"])
                or c.get("known_left_cents", c["left_cents"]) != c["start_cents"] - c["bills_cents"]):
            bad_cols += 1
        prev = c.get("known_left_cents", c["left_cents"])
    cur = plan["current"]
    cur_bad = (cur["now_cents"] - cur["bills_cents"] != cur.get("known_safe_cents", cur["safe_cents"])
               or cur["safe_cents"] != safe["safe_cents"]
               or sorted((r["key"], r["orig_date"], r["amount_cents"]) for r in cur["bills"])
               != sorted((b.get("series_key") or f"bill:{b.get('bill_id')}", b.get("orig_date"), b["bill_cents"]) for b in safe["bills"]))
    out.append({"id": "planner", "label": "The paycheck planner adds up", "ok": bad_cols == 0 and not cur_bad,
                "detail": f"{len(plan['columns'])} paychecks, {bad_cols} not adding up; this paycheck {'differs from' if cur_bad else 'matches'} safe to spend",
                "basis": "pay + carry − bills = left in every column; this paycheck is safe to spend's own bills and figure"})
    occ = {(o["key"], o["orig_date"]): o for o in proj["occurrences"]}
    off = 0
    for b in safe["bills"]:
        o = occ.get((b.get("series_key") or f"bill:{b.get('bill_id')}", b.get("orig_date")))
        if o is None or o["amount_cents"] != b["bill_cents"] or o["date"] != b["date"]:
            off += 1
    for r in recurring:
        s = proj["series"].get(r.get("series_key"))
        if s is None:
            continue
        nxt = s["next"]
        if r.get("next_expected") != (nxt["date"] if nxt else None) or r.get("next_cents") != (nxt["amount_cents"] if nxt else None):
            off += 1
    for c in [plan["current"]] + plan["columns"]:
        for row in c["bills"]:
            o = occ.get((row["key"], row["orig_date"]))
            if o is None or o["amount_cents"] != row["amount_cents"] or o["date"] != row["date"]:
                off += 1
    out.append({"id": "projection", "label": "Every screen shows the same projection", "ok": off == 0,
                "detail": f"{len(proj['occurrences'])} projected dates, {off} shown differently somewhere",
                "basis": "safe to spend, Coming up, Recurring and the planner all read one projection (engine.project)"})
    return out
