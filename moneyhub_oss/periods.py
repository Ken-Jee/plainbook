from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta

from . import catbars, engine
from .taxonomy import OUTFLOW_ROLES

KINDS = ("week", "month", "quarter", "year", "all")
BILL_ROLES = ("fixed", "subscription", "debt")
TILES = {"week": 12, "month": 12, "quarter": 9, "year": 12, "all": 12}


def bounds(kind: str, day: date) -> tuple[date, date]:
    return catbars.bounds(kind, day)


def label(kind: str, s: date) -> str:
    if kind == "week":
        return f"{s.month}/{s.day}"
    if kind == "month":
        return s.strftime("%b")
    if kind == "quarter":
        return f"Q{(s.month - 1) // 3 + 1} '{s.year % 100:02d}"
    return str(s.year)


def windows(kind: str, as_of: date, data_start: date, n: int | None = 12) -> list[tuple[date, date]]:
    out = []
    s, e = bounds(kind, as_of)
    while (n is None or len(out) < n) and e >= data_start:
        out.append((s, e))
        s, e = bounds(kind, s - timedelta(days=1))
    return out[::-1]


def daily_cumulative(txns: list[dict], tax, as_of: date) -> dict:
    rows = [t for t in txns if engine.is_spend(t)]
    cur = as_of.replace(day=1)
    prev = (cur - timedelta(days=1)).replace(day=1)

    def cum(start: date, last_day: int) -> list[int]:
        m = start.isoformat()[:7]
        per_day: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        for t in rows:
            if t["date"][:7] == m and int(t["date"][8:10]) <= last_day:
                per_day[int(t["date"][8:10])][t["category"]] += -t["amount_cents"]
        out, run = [], 0
        for d in range(1, last_day + 1):
            run += _total(engine.rollup(per_day[d], tax), tax) if d in per_day else 0
            out.append(run)
        return out
    return {"this": cum(cur, as_of.day), "last": cum(prev, engine.days_in_month(prev.isoformat()[:7])),
            "days": engine.days_in_month(cur.isoformat()[:7])}


def recent_charges(series: list[dict], txns: list[dict], as_of: date, days: int = 7) -> list[dict]:
    a = (as_of - timedelta(days=days)).isoformat()
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for t in txns:
        if t["amount_cents"] < 0:
            by_key[(t.get("merchant_key"), t["date"][:10])].append(t)
    out = []
    for x in series:
        last = (x.get("last_seen") or "")[:10]
        if x.get("kind") not in catbars.DUE_KINDS or not x.get("active") or not (a <= last <= as_of.isoformat()):
            continue
        hits = by_key.get((x.get("merchant_key"), last))
        if not hits:
            continue
        t = min(hits, key=lambda t: abs(-t["amount_cents"] - (x.get("typical_cents") or 0)))
        out.append({"merchant": x.get("merchant"), "merchant_key": x.get("merchant_key"), "date": last, "txn_id": t["transaction_id"],
                    "amount_cents": -t["amount_cents"]})
    return sorted(out, key=lambda r: r["date"], reverse=True)


def shown_totals(rows: list[dict], tax) -> dict:
    spent = -sum(t["amount_cents"] for t in rows if engine.is_spend(t))
    income = sum(t["amount_cents"] for t in rows if engine.role_of(t, tax) == "income")
    return {"count": len(rows), "spent_cents": spent, "income_cents": income}


def _largest(rows: list[dict], tax, slim, bills: bool, n: int = 5) -> list[dict]:
    seen, out = set(), []
    for t in sorted(rows, key=lambda t: t["amount_cents"]):
        if not bills and tax.role(t["category"]) in BILL_ROLES:
            continue
        k = t.get("merchant_key") or t.get("merchant")
        if k in seen:
            continue
        seen.add(k)
        out.append(slim(t))
        if len(out) == n:
            break
    return out


def _total(rolled: dict[str, int], tax) -> int:
    return sum(v for nid, v in rolled.items() if tax.depth(nid) == 0 and tax.role(nid) in OUTFLOW_ROLES)


def _window(rows: list[dict], spend_rows: list[dict], tax, s: date, e: date, as_of: date) -> dict:
    a, b = s.isoformat(), min(e, as_of).isoformat()
    leaf: dict[str, int] = defaultdict(int)
    for t in spend_rows:
        if a <= t["date"][:10] <= b:
            leaf[t["category"]] += -t["amount_cents"]
    rolled = engine.rollup(leaf, tax)
    income = sum(t["amount_cents"] for t in rows if a <= t["date"][:10] <= b and engine.role_of(t, tax) == "income")
    return {"rolled": rolled, "spend_cents": _total(rolled, tax), "income_cents": income}


def spent_between(rows: list[dict], tax, s: date, e: date, as_of: date) -> tuple[list[tuple[str, int]], int, int]:
    """Spending by top category, all spending, and income between two days, added up as on the Spending page."""
    w = _window(rows, [t for t in rows if engine.is_spend(t)], tax, s, e, as_of)
    top = [(n, v) for n, v in w["rolled"].items() if v and tax.depth(n) == 0 and tax.role(n) in OUTFLOW_ROLES]
    return sorted(top, key=lambda nv: (-nv[1], nv[0])), w["spend_cents"], w["income_cents"]


def month_spend(txns: list[dict], tax, as_of: date, months) -> dict[str, int]:
    rows = [t for t in txns if t["date"][:10] <= as_of.isoformat()]
    spend_rows = [t for t in rows if engine.is_spend(t)]
    out = {}
    for m in sorted(set(months)):
        s, e = bounds("month", date.fromisoformat(m + "-01"))
        out[m] = _window(rows, spend_rows, tax, s, e, as_of)["spend_cents"]
    return out


def figures(kind: str, txns: list[dict], tax, as_of: date, n: int | None = None, at: date | None = None) -> dict:
    if kind not in KINDS:
        raise ValueError(kind)
    n = n or TILES[kind]
    rows = [t for t in txns if t["date"][:10] <= as_of.isoformat()]
    if not rows:
        return {"kind": kind, "tiles": [], "selected": None, "empty": True}
    data_start = date.fromisoformat(min(t["date"][:10] for t in rows))
    tile_kind = "year" if kind == "all" else kind
    every = windows(tile_kind, as_of, data_start, None)
    i = len(every) - 1
    if at is not None and kind != "all":
        hit = [j for j, (s, _) in enumerate(every) if s == bounds(kind, at)[0]]
        if not hit:
            raise ValueError("at")
        i = hit[0]
    wins = every[-n:] if i >= len(every) - n else every[max(0, i - n + 1):i + 1]
    spend_rows = [t for t in rows if engine.is_spend(t)]

    def window_figures(s: date, e: date) -> dict:
        return _window(rows, spend_rows, tax, s, e, as_of)

    tiles = []
    for s, e in wins:
        f = window_figures(s, e)
        tiles.append({"start": s.isoformat(), "end": e.isoformat(), "label": label(tile_kind, s), "partial": e >= as_of,
                      "selected": kind == "all" or (s, e) == every[i], "spend_cents": f["spend_cents"], "income_cents": f["income_cents"]})
    if kind == "all":
        sel = window_figures(data_start, as_of)
        months = catbars._months_between(data_start.isoformat()[:7], as_of.isoformat()[:7])
        month_totals = [window_figures(*bounds("month", date.fromisoformat(m + "-01")))["spend_cents"] for m in months]
        months_txt = {"from": data_start.isoformat(), "months": len(months),
                      "avg_cents": int(round(sum(month_totals) / len(months))) if months else None}
        cat_all = catbars.figures("all", rows, tax, as_of, {}, [], [])["nodes"]
    else:
        s, e = every[i]
        sel = window_figures(s, e)
        months_txt = None
    rolled = sel["rolled"]
    if kind != "all":
        cat_all = {}
    buckets = []
    for b in tax.buckets():
        if tax.role(b) not in OUTFLOW_ROLES or not rolled.get(b):
            continue
        kids = [{"id": k, "label": tax.label(k), "cents": rolled.get(k, 0)} for k in tax.kids(b) if rolled.get(k)]
        buckets.append({"id": b, "label": tax.label(b), "role": tax.role(b), "bill": tax.role(b) in BILL_ROLES, "cents": rolled[b],
                        "kids": sorted(kids, key=lambda k: -k["cents"]),
                        "avg_month_cents": (cat_all.get(b) or {}).get("average_cents")})
    buckets.sort(key=lambda b: -b["cents"])
    total = sel["spend_cents"]
    for b in buckets:
        b["share"] = round(b["cents"] / total, 4) if total else 0
    if kind == "all":
        ra, rb = data_start.isoformat(), as_of.isoformat()
    else:
        ra, rb = every[i][0].isoformat(), min(every[i][1], as_of).isoformat()
    by_bucket: dict[str, list[dict]] = defaultdict(list)
    for t in spend_rows:
        if ra <= t["date"][:10] <= rb:
            anc = tax.ancestors(t["category"]) or [t["category"]]
            by_bucket[anc[0]].append(t)
    for b in buckets:
        rws = sorted(by_bucket.get(b["id"], []), key=lambda t: t["date"], reverse=True)
        b["count"] = len(rws)
        b["rows"] = [{"id": t["transaction_id"], "date": t["date"][:10], "merchant": t.get("merchant"), "merchant_key": t.get("merchant_key"),
                      "category": t["category"], "category_label": tax.label(t["category"]), "amount_cents": t["amount_cents"], "pending": bool(t.get("pending"))}
                     for t in rws[:40]]
    period_rows = sorted([t for t in spend_rows if ra <= t["date"][:10] <= rb], key=lambda t: t["date"], reverse=True)
    slim = lambda t: {"id": t["transaction_id"], "date": t["date"][:10], "merchant": t.get("merchant"), "merchant_key": t.get("merchant_key"),
                      "category": t["category"], "category_label": tax.label(t["category"]), "amount_cents": t["amount_cents"],
                      "pending": bool(t.get("pending"))}
    freq: dict[str, list[dict]] = defaultdict(list)
    for t in engine.merge_splits(period_rows):  # a split charge is one visit, at what was paid
        if t["amount_cents"] < 0:
            freq[t.get("merchant_key") or t.get("merchant") or "?"].append(t)
    frequent = sorted(([{"merchant": v[0].get("merchant"), "merchant_key": k, "count": len(v), "total_cents": -sum(x["amount_cents"] for x in v),
                         "avg_cents": int(round(-sum(x["amount_cents"] for x in v) / len(v)))} for k, v in freq.items() if len(v) >= 2]),
                      key=lambda f: (-f["count"], -f["total_cents"]))
    out = {"kind": kind, "tiles": tiles, "spend_cents": total, "income_cents": sel["income_cents"],
           "net_cents": sel["income_cents"] - total, "buckets": buckets, "as_of": as_of.isoformat(),
           "bills_cents": sum(b["cents"] for b in buckets if b["bill"]),
           "rows": [slim(t) for t in (period_rows if kind == "week" else period_rows[:60])], "row_count": len(period_rows),
           "largest": _largest(period_rows, tax, slim, bills=True),
           "largest_nobills": _largest(period_rows, tax, slim, bills=False),
           "frequent": frequent[:5]}
    if kind == "all":
        out["all"] = months_txt
        out["avg_month_cents"] = months_txt["avg_cents"]
    else:
        s, e = every[i]
        out.update(start=s.isoformat(), end=e.isoformat(), label=label(kind, s), partial=e >= as_of, current=i == len(every) - 1)
        if i > 0:
            ps, pe = every[i - 1]
            to = pe if e <= as_of else min(ps + (as_of - s), pe)
            out["prev"] = {"start": ps.isoformat(), "end": pe.isoformat(), "to": to.isoformat(), "label": label(kind, ps),
                           "spend_cents": window_figures(ps, pe)["spend_cents"], "to_date_cents": window_figures(ps, to)["spend_cents"]}
    return out
