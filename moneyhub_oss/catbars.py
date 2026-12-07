from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, timedelta

from . import engine, folders as foldersmod
from .taxonomy import OUTFLOW_ROLES

PERIODS = ("week", "month", "quarter", "year", "all")
WINDOW = 6
MIN_TYPICAL = {"week": 2, "month": 2, "quarter": 2, "year": 1}
DUE_KINDS = ("bill", "subscription", "debt_payment")


def bounds(period: str, day: date) -> tuple[date, date]:
    if period == "week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    if period == "month":
        start = day.replace(day=1)
        return start, start.replace(day=engine.days_in_month(start.isoformat()[:7]))
    if period == "quarter":
        q0 = (day.month - 1) // 3 * 3 + 1
        start = date(day.year, q0, 1)
        return start, (date(day.year + 1, 1, 1) if q0 == 10 else date(day.year, q0 + 3, 1)) - timedelta(days=1)
    if period == "year":
        return date(day.year, 1, 1), date(day.year, 12, 31)
    raise ValueError(period)


def complete_periods(period: str, as_of: date, data_start: date | None, months: list[str] | None = None) -> list[tuple[date, date]]:
    if data_start is None:
        return []
    if period == "month":
        out = []
        for m in months or []:
            s = date.fromisoformat(m + "-01")
            out.append((s, bounds("month", s)[1]))
        return out
    cur_start = bounds(period, as_of)[0]
    out = []
    p_end = cur_start - timedelta(days=1)
    while len(out) < WINDOW:
        s, e = bounds(period, p_end)
        covered = data_start <= s if period == "week" else data_start <= s + timedelta(days=6)
        if not covered:
            break
        out.append((s, e))
        p_end = s - timedelta(days=1)
    return out[::-1]


def period_label(period: str, start: date) -> str:
    if period == "week":
        return f"week of {start.isoformat()}"
    if period == "month":
        return start.isoformat()[:7]
    if period == "quarter":
        return f"Q{(start.month - 1) // 3 + 1} {start.year}"
    if period == "year":
        return str(start.year)
    return "all time"


def _tol(cadence: str) -> int:
    return next(t for n, _, t in engine.CADENCES if n == cadence)


def due_items(recurring: list[dict], listed: list[dict], txns: list[dict], as_of: date, end: date, tax) -> list[dict]:
    from .statements import amount_for, credit_for
    by_series = {b["series_key"]: b for b in listed if b.get("matched") and b.get("series_key") and b.get("active", 1)}
    pending: dict[str, list[dict]] = defaultdict(list)
    for t in txns:
        if t.get("pending") and t["amount_cents"] < 0:
            pending[t["merchant_key"]].append(t)
    out = []
    for r in recurring:
        if not (r["active"] and r["kind"] in DUE_KINDS and engine.counts_as_due(r) and r.get("next_expected")):
            continue
        cat = r.get("category")
        if not cat or cat not in tax.nodes or tax.role(cat) not in OUTFLOW_ROLES:
            continue
        d = date.fromisoformat(r["next_expected"])
        tol = _tol(r["cadence"])
        typ = r["typical_cents"] if r.get("band") else None
        if not r.get("late") and any(d - timedelta(days=tol) <= date.fromisoformat(t["date"]) <= as_of and foldersmod.in_band(t, typ)
                                     for t in pending.get(r["merchant_key"], ())):
            d = engine.step(d, r["cadence"])
        bill = by_series.get(r["series_key"])
        last = min(end, date.fromisoformat(r["ends_on"])) if r.get("ends_on") else end
        while d <= last:
            if not credit_for(bill, d):
                st = amount_for(bill, d)
                out.append({"key": r["series_key"], "label": r["merchant"], "merchant_key": r["merchant_key"], "series_key": r["series_key"],
                            "bill_id": bill.get("id") if bill else None, "category": cat, "date": d.isoformat(), "kind": r["kind"],
                            "cents": st if st is not None else r["typical_cents"], "estimate": False, "late": bool(r.get("late")) and d < as_of,
                            "basis": "the biller's statement" if st is not None else f"typical of {r.get('occurrences', '?')} charges"})
            d = engine.step(d, r["cadence"])
    from .bills import occurrences
    for b in listed:
        cat = b.get("category")
        if b.get("keyed") and not b.get("matched"):
            if (not b.get("active", 1) or b.get("ended") or not b.get("next_expected") or not b.get("amount_cents")
                    or (b.get("paid_from") or "") == "elsewhere" or not cat or cat not in tax.nodes or tax.role(cat) not in OUTFLOW_ROLES):
                continue
            first = date.fromisoformat(b["next_expected"])
            for d in occurrences(b, first, end, as_of):
                if credit_for(b, d):
                    continue
                st = amount_for(b, d)
                out.append({"key": f"bill:{b['id']}", "label": b["label"], "merchant_key": b.get("match_key"), "series_key": None,
                            "bill_id": b.get("id"), "category": cat, "date": d.isoformat(), "kind": b.get("kind") or "bill",
                            "cents": st if st is not None else int(b["amount_cents"]), "estimate": bool(b.get("estimate")) and st is None,
                            "late": d < as_of, "keyed": True, "basis": b.get("basis") or "your amount and dates"})
            continue
        if not b.get("active", 1) or b.get("matched") or b.get("series_key") or not b.get("due_day"):
            continue
        if (b.get("paid_from") or "") == "elsewhere" or not cat or cat not in tax.nodes or tax.role(cat) not in OUTFLOW_ROLES:
            continue
        d = engine.next_due(int(b["due_day"]), as_of)
        while d <= end:
            st = amount_for(b, d)
            cents = st if st is not None else b.get("amount_cents")
            if cents and not credit_for(b, d):
                out.append({"key": f"bill:{b['id']}", "label": b["label"], "merchant_key": None, "series_key": None, "bill_id": b.get("id"),
                            "category": cat, "date": d.isoformat(), "kind": "bill", "cents": int(cents), "estimate": st is None, "late": False,
                            "basis": "the biller's statement; not seen in the bank data yet" if st is not None else "from your list; not seen in the bank data yet"})
            nxt = engine._add_months(d.replace(day=1), 1)
            d = nxt.replace(day=min(int(b["due_day"]), engine.days_in_month(nxt.isoformat()[:7])))
    out.sort(key=lambda x: (x["date"], x["label"]))
    return out


def _spend_rows(txns: list[dict]) -> list[dict]:
    return [t for t in txns if engine.is_spend(t)]


def _sum_by(rows: list[dict], start: date, end: date) -> dict[str, int]:
    a, b = start.isoformat(), end.isoformat()
    out: dict[str, int] = defaultdict(int)
    for t in rows:
        if a <= t["date"][:10] <= b:
            out[t["category"]] += -t["amount_cents"]
    return out


def _median(vals: list[int], need: int) -> int | None:
    return int(statistics.median(vals)) if len(vals) >= need else None


def figures(period: str, txns: list[dict], tax, as_of: date, ts: dict, recurring: list[dict], listed: list[dict]) -> dict:
    if period not in PERIODS:
        raise ValueError(period)
    rows = _spend_rows(txns)
    data_start = date.fromisoformat(min(t["date"] for t in txns)[:10]) if txns else None
    first: dict[str, str] = {}
    for t in rows:
        for a in tax.ancestors(t["category"]) or [t["category"]]:
            if a not in first or t["date"] < first[a]:
                first[a] = t["date"][:10]
    nodes = [n for n in tax.walk() if tax.role(n) in OUTFLOW_ROLES]
    if period == "all":
        return _all_time(rows, tax, as_of, nodes, first)
    start, end = bounds(period, as_of)
    spent = engine.rollup(_sum_by(rows, start, as_of), tax)
    due = due_items(recurring, listed, txns, as_of, end, tax)
    due_by: dict[str, list[dict]] = defaultdict(list)
    for x in due:
        for a in tax.ancestors(x["category"]) or [x["category"]]:
            due_by[a].append(x)
    windows = complete_periods(period, as_of, data_start, ts.get("typical_from"))
    per_window = [engine.rollup(_sum_by(rows, s, e), tax) for s, e in windows]
    need = MIN_TYPICAL[period]
    out = {}
    for n in nodes:
        items = due_by.get(n, [])
        if not (first.get(n) or items):
            continue
        s = spent.get(n, 0)
        due_cents = sum(x["cents"] for x in items)
        history = bool(first.get(n) and first[n] < start.isoformat())
        vals = [w.get(n, 0) for w in per_window]
        typ = _median(vals, need) if history else None
        out[n] = {"spent_cents": s, "due_cents": due_cents, "projected_cents": s + due_cents, "typical_cents": typ,
                  "typical_n": len(vals) if typ is not None else 0, "history": history,
                  "due": [{k: x[k] for k in ("label", "date", "cents", "estimate", "late", "kind", "basis")} for x in items]}
    roots = [n for n in nodes if tax.depth(n) == 0]
    tot_spent = sum(spent.get(n, 0) for n in roots)
    tot_due = sum(x["cents"] for x in due)
    tvals = [sum(w.get(n, 0) for n in roots) for w in per_window]
    tot_typ = _median(tvals, need) if data_start and data_start < start else None
    total = {"spent_cents": tot_spent, "due_cents": tot_due, "projected_cents": tot_spent + tot_due, "typical_cents": tot_typ,
             "typical_n": len(tvals) if tot_typ is not None else 0}
    return {"period": period, "start": start.isoformat(), "end": end.isoformat(), "as_of": as_of.isoformat(), "nodes": out, "total": total,
            "typical_periods": [period_label(period, s) for s, _ in windows], "due_total_cents": tot_due,
            "basis": basis(period, len(windows), start, end)}


def _all_time(rows: list[dict], tax, as_of: date, nodes: list[str], first: dict[str, str]) -> dict:
    cur = as_of.isoformat()[:7]
    total = engine.rollup(_sum_by(rows, date(1970, 1, 1), as_of), tax)
    by_month: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for t in rows:
        if t["date"][:10] <= as_of.isoformat():
            by_month[t["date"][:7]][t["category"]] += -t["amount_cents"]
    rolled = {m: engine.rollup(v, tax) for m, v in by_month.items() if m < cur}
    out = {}
    for n in nodes:
        if not first.get(n):
            continue
        months = _months_between(first[n][:7], cur)
        avg = int(round(sum(rolled.get(m, {}).get(n, 0) for m in months) / len(months))) if months else None
        out[n] = {"spent_cents": total.get(n, 0), "average_cents": avg, "average_n": len(months), "first": first[n], "history": bool(months)}
    roots = [n for n in nodes if tax.depth(n) == 0]
    first_any = min((first[n] for n in roots if first.get(n)), default=None)
    months = _months_between(first_any[:7], cur) if first_any else []
    msum = sum(sum(rolled.get(m, {}).get(n, 0) for n in roots) for m in months)
    total = {"spent_cents": sum(total.get(n, 0) for n in roots), "average_cents": int(round(msum / len(months))) if months else None,
             "average_n": len(months), "first": first_any}
    return {"period": "all", "start": None, "end": as_of.isoformat(), "as_of": as_of.isoformat(), "nodes": out, "total": total,
            "basis": basis("all", 0, None, as_of)}


def _months_between(first: str, cur: str) -> list[str]:
    out, m = [], first
    while m < cur and len(out) < 1200:
        out.append(m)
        m = engine.next_month(m)
    return out


def basis(period: str, n: int, start: date | None, end: date) -> dict:
    if period == "all":
        return {"spent": f"every charge to {end.isoformat()}: posted and pending, refunds netted, transfers and income excluded",
                "average": "the complete months from the category's first charge, added up and divided by their number; "
                           "this month is in the total, not in the average"}
    unit = {"week": "weeks (Monday to Sunday)", "month": "full months", "quarter": "complete calendar quarters",
            "year": "complete calendar years"}[period]
    return {"spent": f"charges dated {start.isoformat()} to today: posted and pending, refunds netted, transfers and income excluded",
            "projected": f"spent so far + every bill, subscription and debt payment still due by {end.isoformat()}: detected ones at "
                         f"their typical amount (or the biller's statement), cancelled and \"not a bill\" left out; bills from your list "
                         f"the bank has not shown are estimates. Scheduled items only: no guess for the rest of the period's spending",
            "typical": (f"median of the last {n} {unit}" + (" with activity, data-gap months left out (the same months as Spend's typical)" if period == "month" else "")
                        + "; never the current period") if n else f"no complete {unit} in the bank data yet"}


def _due_in_folder(x: dict, members: list[dict], tax, ctx: dict) -> bool:
    fake = {"transaction_id": "due:" + x["key"], "merchant_key": x.get("merchant_key") or "", "category": x["category"],
            "amount_cents": -x["cents"], "name": x["label"], "merchant_name": x["label"], "merchant": x["label"]}
    nodes: dict[str, set] = {}
    ins = [m for m in members if m.get("mode") != "out" and m["kind"] != "txn"]
    outs = [m for m in members if m.get("mode") == "out" and m["kind"] != "txn"]

    def hit(m):
        if m["kind"] == "bill" and x.get("bill_id") is not None and str(m["ref"]) == str(x["bill_id"]):
            return True
        if m["kind"] in ("series", "bill", "merchant", "rule") and not x.get("merchant_key"):
            return False
        return foldersmod._member_matches(m, fake, tax, ctx, nodes)
    return any(hit(m) for m in ins) and not any(hit(m) for m in outs)


def folder_figures(period: str, fd: dict, folder_list: list[dict], txns: list[dict], tax, as_of: date, ts: dict,
                   recurring: list[dict], listed: list[dict]) -> list[dict]:
    data_start = date.fromisoformat(min(t["date"] for t in txns)[:10]) if txns else None
    out = []
    if period != "all":
        start, end = bounds(period, as_of)
        due = due_items(recurring, listed, txns, as_of, end, tax)
        windows = complete_periods(period, as_of, data_start, ts.get("typical_from"))
    for f in folder_list:
        rows = [fd["rows"][i] for i in dict.fromkeys(fd["membership"].get(f["id"], ()))]
        rows = _spend_rows(rows)
        first = min((t["date"][:10] for t in rows), default=None)
        item = {"slug": f["slug"], "name": f["name"]}
        if period == "all":
            tot = sum(-t["amount_cents"] for t in rows if t["date"][:10] <= as_of.isoformat())
            months = _months_between(first[:7], as_of.isoformat()[:7]) if first else []
            mtot = sum(-t["amount_cents"] for t in rows if t["date"][:7] in set(months))
            item.update(spent_cents=tot, average_cents=int(round(mtot / len(months))) if months else None, average_n=len(months),
                        history=bool(months), empty=not rows)
        else:
            a = start.isoformat()
            s = sum(-t["amount_cents"] for t in rows if a <= t["date"][:10] <= as_of.isoformat())
            mine = [x for x in due if _due_in_folder(x, fd["members"].get(f["id"], []), tax, fd["ctx"])]
            history = bool(first and first < a)
            vals = [sum(-t["amount_cents"] for t in rows if ws.isoformat() <= t["date"][:10] <= we.isoformat()) for ws, we in windows]
            typ = _median(vals, MIN_TYPICAL[period]) if history else None
            dc = sum(x["cents"] for x in mine)
            item.update(spent_cents=s, due_cents=dc, projected_cents=s + dc, typical_cents=typ, typical_n=len(vals) if typ is not None else 0,
                        history=history, empty=not rows and not mine,
                        due=[{k: x[k] for k in ("label", "date", "cents", "estimate", "late", "kind", "basis")} for x in mine])
        out.append(item)
    return out
