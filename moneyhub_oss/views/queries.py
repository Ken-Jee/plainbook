from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

from ..agents import audit as audit_mod
from ..taxonomy import OUTFLOW_ROLES

SOURCES = ("transactions", "balances", "bills", "subscriptions", "spending")
GROUPS = ("day", "week", "month", "category")
METRICS = ("sum", "count")
MAX_LIMIT = 500
_QUERY_KEYS = {"source", "filter", "group", "metric", "limit"}
_FILTER_KEYS = {"account", "category", "from", "to"}
_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


class QueryError(ValueError):
    pass


def _text(value, where: str, limit: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise QueryError(f"{where} must be text")
    if len(value) > limit:
        raise QueryError(f"{where} is longer than {limit} characters")
    return value


def _day(value, where: str) -> str:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise QueryError(f"{where} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise QueryError(f"{where} must be YYYY-MM-DD") from None


def _month_period(filt: dict) -> str | None:
    start, end = filt.get("from"), filt.get("to")
    if not start and not end:
        return None
    if not start or not end:
        raise QueryError("spending cards take both from and to, or neither")
    first = date.fromisoformat(start)
    last = date.fromisoformat(end)
    if first.day != 1 or (first.year, first.month) != (last.year, last.month):
        raise QueryError("spending cards cover one whole calendar month")
    if last.day != calendar.monthrange(last.year, last.month)[1]:
        raise QueryError("spending cards cover one whole calendar month")
    return f"{first.year:04d}-{first.month:02d}"


def _semantic(spec: dict) -> None:
    source = spec["source"]
    filt = spec.get("filter") or {}
    group = spec.get("group")
    if source in ("bills", "subscriptions", "spending") and "account" in filt:
        raise QueryError(f"{source} cards are not tied to an account")
    if source == "balances":
        if set(filt) - {"account"}:
            raise QueryError("balances cards take an account filter only")
        if group:
            raise QueryError("balances cards do not group")
    if source == "spending":
        if group and group != "category":
            raise QueryError("spending cards group by category")
        if group == "category" and spec.get("metric") == "count":
            raise QueryError("spending cards group by amount, not by count")
        _month_period(filt)


def normalise(query) -> dict:
    if not isinstance(query, dict):
        raise QueryError("a card query must be a JSON object")
    unknown = sorted(set(query) - _QUERY_KEYS, key=str)
    if unknown:
        raise QueryError(f"query has unknown key {str(unknown[0])[:40]}")
    source = query.get("source")
    if source not in SOURCES:
        raise QueryError(f"source must be one of {', '.join(SOURCES)}")
    out = {"source": source}
    raw_filter = query.get("filter")
    if raw_filter is None:
        raw_filter = {}
    if not isinstance(raw_filter, dict):
        raise QueryError("filter must be a JSON object")
    unknown = sorted(set(raw_filter) - _FILTER_KEYS, key=str)
    if unknown:
        raise QueryError(f"filter has unknown key {str(unknown[0])[:40]}")
    filt = {}
    if "account" in raw_filter:
        filt["account"] = _text(raw_filter["account"], "filter.account", 120)
    if "category" in raw_filter:
        filt["category"] = _text(raw_filter["category"], "filter.category", 80)
    if "from" in raw_filter:
        filt["from"] = _day(raw_filter["from"], "filter.from")
    if "to" in raw_filter:
        filt["to"] = _day(raw_filter["to"], "filter.to")
    if filt.get("from") and filt.get("to") and filt["from"] > filt["to"]:
        raise QueryError("filter.from is after filter.to")
    if filt:
        out["filter"] = filt
    group = query.get("group")
    if group is not None:
        if group not in GROUPS:
            raise QueryError(f"group must be one of {', '.join(GROUPS)}")
        out["group"] = group
    metric = query.get("metric")
    if metric is None:
        metric = "sum"
    if metric not in METRICS:
        raise QueryError(f"metric must be one of {', '.join(METRICS)}")
    out["metric"] = metric
    limit = query.get("limit")
    if limit is not None:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= MAX_LIMIT:
            raise QueryError(f"limit must be a whole number from 1 to {MAX_LIMIT}")
        out["limit"] = limit
    _semantic(out)
    return out


def _within(day, filt: dict) -> bool:
    if not day:
        return not (filt.get("from") or filt.get("to"))
    stamp = day[:10]
    if filt.get("from") and stamp < filt["from"]:
        return False
    if filt.get("to") and stamp > filt["to"]:
        return False
    return True


def _category(rows: list[dict], wanted: str | None) -> list[dict]:
    if not wanted:
        return rows
    return [row for row in rows if row.get("category") == wanted or row.get("category_path") == wanted]


def _bucket(value: str, group: str) -> str | None:
    try:
        day = date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None
    if group == "day":
        return day.isoformat()
    if group == "week":
        return (day - timedelta(days=day.weekday())).isoformat()
    if group == "month":
        return day.isoformat()[:7]
    return None


def _groups(rows: list[dict], group: str, metric: str, amount_key: str, date_key: str,
            category_key: str = "category") -> list[dict]:
    buckets: dict[str, dict] = {}
    for row in rows:
        if group == "category":
            key = row.get(category_key) or "uncategorized"
        else:
            key = _bucket(row.get(date_key), group)
            if key is None:
                continue
        bucket = buckets.setdefault(key, {"key": key, "value": 0, "count": 0})
        bucket["count"] += 1
        if metric == "sum":
            bucket["value"] += row.get(amount_key) or 0
        else:
            bucket["value"] += 1
    return [buckets[key] for key in sorted(buckets)]


def _out(source: str, spec: dict, rows: list[dict], value: int, count: int, groups: list[dict],
         truncated: bool = False) -> dict:
    result = {"source": source, "metric": spec["metric"], "value": value, "count": count,
              "rows": rows, "groups": groups, "truncated": truncated}
    if spec.get("group"):
        result["group"] = spec["group"]
    return result


def _transactions(q, spec: dict) -> dict:
    filt = spec.get("filter") or {}
    limit = spec.get("limit", 100)
    category = filt.get("category")
    found = q.search_transactions(None, filt.get("account"), filt.get("from"), filt.get("to"), limit, category, card=True)
    summary = q.transaction_summary(filt.get("account"), filt.get("from"), filt.get("to"), category,
                                    spec.get("group"), spec["metric"])
    return _out("transactions", spec, found["items"], summary["value"], summary["count"], summary["groups"],
                bool(found.get("truncated")))


def _balances(q, spec: dict) -> dict:
    filt = spec.get("filter") or {}
    found = q.get_balances(filt.get("account"))
    rows = found["balances"]
    value = found["net_worth_cents"] if spec["metric"] == "sum" else found["count"]
    return _out("balances", spec, rows, value, found["count"], [])


def _bills(q, spec: dict) -> dict:
    filt = spec.get("filter") or {}
    limit = spec.get("limit", 100)
    rows = _category(q.list_bills()["bills"], filt.get("category"))
    rows = [row for row in rows if _within(row.get("next_date"), filt)]
    cut = len(rows) > limit
    rows = rows[:limit]
    metric = spec["metric"]
    group = spec.get("group")
    groups = _groups(rows, group, metric, "amount_cents", "next_date") if group else []
    value = sum(row.get("amount_cents") or 0 for row in rows) if metric == "sum" else len(rows)
    return _out("bills", spec, rows, value, len(rows), groups, cut)


def _subscriptions(q, spec: dict) -> dict:
    filt = spec.get("filter") or {}
    limit = spec.get("limit", 100)
    rows = _category(q.list_subscriptions()["subscriptions"], filt.get("category"))
    rows = [row for row in rows if _within(row.get("next_expected"), filt)]
    cut = len(rows) > limit
    rows = rows[:limit]
    metric = spec["metric"]
    group = spec.get("group")
    groups = _groups(rows, group, metric, "yearly_cents", "next_expected") if group else []
    value = sum(row.get("yearly_cents") or 0 for row in rows) if metric == "sum" else len(rows)
    return _out("subscriptions", spec, rows, value, len(rows), groups, cut)


def _spending(q, spec: dict) -> dict:
    filt = spec.get("filter") or {}
    period = _month_period(filt)
    counted = spec["metric"] == "count"
    found = q.spending_summary(period, include_counts=counted)
    rows = _category(found["by_category"], filt.get("category"))
    part = filt.get("category")
    # The summary names top-level groups only, so a subcategory is added up from its own transactions.
    if part in q.tax.nodes and q.tax.depth(part) > 0 and q.tax.role(part) in OUTFLOW_ROLES:
        own = q.transaction_summary(None, found["from"], found["to"], part)
        if own["count"]:
            rows.append({"category": part, "path": q.tax.path(part), "label": q.tax.label(part), "amount_cents": -own["value"],
                         "transaction_count": own["count"]})
    group = spec.get("group")
    groups = []
    if group == "category":
        groups = [{"key": row["category"], "value": row["amount_cents"], "count": 1} for row in rows]
    if filt.get("category"):
        value = sum(row.get("amount_cents") or 0 for row in rows)
        count = sum(row["transaction_count"] for row in rows) if counted else len(rows)
    else:
        value = found["total_cents"]
        count = found["transaction_count"]
    if counted:
        value = count
        for row in rows:
            row.pop("transaction_count", None)
    return _out("spending", spec, rows, value, count, groups)


def run(q, query) -> dict:
    spec = normalise(query)
    source = spec["source"]
    if source == "transactions":
        return _transactions(q, spec)
    if source == "balances":
        return _balances(q, spec)
    if source == "bills":
        return _bills(q, spec)
    if source == "subscriptions":
        return _subscriptions(q, spec)
    return _spending(q, spec)


def _failed_card(q) -> dict:
    token_id = getattr(q, "token_id", None)
    if token_id is not None:
        try:
            audit_mod.record(q.hub.hub, token_id, "render_view_data", "views", "read", False, 0)
        except Exception:
            pass
    return {"error": "this card could not be rendered"}


def render(q, layout: dict) -> dict:
    pages = []
    for page in layout["pages"]:
        cards = []
        for card in page["cards"]:
            if card["widget"] == "note":
                data = {"text": card["options"]["text"]}
            else:
                try:
                    data = run(q, card["query"])
                except Exception:
                    data = _failed_card(q)
            cards.append({"id": card["id"], "title": card["title"], "widget": card["widget"], "data": data})
        pages.append({"id": page["id"], "title": page["title"], "cards": cards})
    return {"version": layout.get("version", 1), "pages": pages}
