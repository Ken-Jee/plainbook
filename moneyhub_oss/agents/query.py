from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta

from .. import engine, hubdb
from ..source import USABLE
from ..taxonomy import PLAID_MAP
from . import scopes as scopes_mod


class AgentInputError(ValueError):
    pass


class AgentDenied(PermissionError):
    pass


class AgentConflict(Exception):
    pass


def today() -> date:
    override = os.environ.get("MONEYHUB_TODAY")
    return date.fromisoformat(override) if override else date.today()


def mask_account(value: str | None) -> str | None:
    if not value:
        return value
    return ("****" + value[-4:]) if len(value) > 4 else "****"


def alias_account(value: str | None, known) -> str | None:
    """The masked id an agent sees: the last four characters, plus -2, -3... when other accounts share them,
    numbered in account id order. It never reveals more than the last four characters."""
    masked = mask_account(value)
    peers = sorted(a for a in known if mask_account(a) == masked)
    if value not in peers or len(peers) < 2 or peers.index(value) == 0:
        return masked
    return f"{masked}-{peers.index(value) + 1}"


def _day(value, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) != 10:
        raise AgentInputError(f"{field} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise AgentInputError(f"{field} must be YYYY-MM-DD") from None


def _account_id(value) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 120:
        raise AgentInputError("account must be an account id")
    return value.strip()


def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _merge_window(date_from: str | None, date_to: str | None, lo: str | None, hi: str | None):
    start = max([d for d in (date_from, lo) if d], default=None)
    end = min([d for d in (date_to, hi) if d], default=None)
    if start and end and start > end:
        return None, None, False
    return start, end, True


def bill_sort_key(item: dict, date_key: str = "next_date") -> tuple:
    """Date, then list bills by number, then bank bills by key."""
    i = item["id"]
    return (item.get(date_key) or "9999-12-31", i if isinstance(i, int) else 0, i if isinstance(i, str) else "")


def _label(value) -> dict:
    return {"label": value} if value else {}


def _due(b: dict) -> dict:
    """One bill inside safe to spend; its name came from a bank or the user, so it stays untrusted."""
    return {"date": b["date"], "amount_cents": b.get("amount_cents"), "bill_cents": b.get("bill_cents"),
            "covered_cents": b.get("covered_cents") or 0, "late": bool(b.get("late")), "estimate": bool(b.get("estimate")),
            "untrusted": _label(b.get("merchant"))}


def _planned(r: dict) -> dict:
    return {"date": r["date"], "amount_cents": r.get("amount_cents"), "kind": r.get("kind"), "category": r.get("category"),
            "late": bool(r.get("late")), "estimate": bool(r.get("estimate") or r.get("uncertain")),
            "untrusted": _label(r.get("label"))}


class Query:
    def __init__(self, hub, grant):
        self.hub = hub
        self.grant = grant
        if hasattr(hub, "_fresh_money"):
            hub._fresh_money()
        self.tax = hubdb.load_taxonomy(hub.hub)

    def _scopes(self, data_type: str) -> list:
        found = [s for s in self.grant.scopes if s.data_type == data_type and s.mode == "read"]
        if not found and not self.grant.scopes and (data_type, "read") in self.grant.allowed:
            return [scopes_mod.Scope(data_type, "read")]
        return found

    def _scopes_for(self, data_type: str, mode: str) -> list:
        found = [s for s in self.grant.scopes if s.data_type == data_type and s.mode == mode]
        if not found and not self.grant.scopes and (data_type, mode) in self.grant.allowed:
            return [scopes_mod.Scope(data_type, mode)]
        return found

    def _known_accounts(self) -> set[str]:
        return {r[0] for r in self.hub.money.conn.execute("SELECT account_id FROM accounts")}

    def masked_id(self, account: str | None) -> str | None:
        if not hasattr(self, "_ids"):
            self._ids = self._known_accounts()
        return alias_account(account, self._ids)

    def _receipt_cats(self) -> dict[str, str]:
        side = self.hub._receipt_side()
        return {ln["transaction_id"]: ln["category"] for ln in side["links"]
                if ln["state"] == "linked" and ln["category"]
                and engine.receipt_counts(side["receipts"].get(ln["receipt_id"]) or {})}

    def _resolve_account(self, value, scopes: list) -> str | None:
        account = _account_id(value)
        if account is None:
            return None
        if all(s.redaction != "full" for s in scopes):
            raise AgentDenied("an account filter requires a full-redaction grant")
        if not any(not s.accounts or account in s.accounts for s in scopes):
            raise AgentDenied("that account is outside this token's grant")
        if account not in self._known_accounts():
            raise AgentInputError("no such account")
        return account

    def _redaction(self, scopes: list, account: str | None, day: str | None) -> str:
        hits = []
        for s in scopes:
            if s.accounts and (account is None or account not in s.accounts):
                continue
            if s.date_from or s.date_to:
                if day is None or day < (s.date_from or "0001-01-01") or day > (s.date_to or "9999-12-31"):
                    continue
            hits.append(s)
        if not hits:
            raise AgentDenied("that row is outside this token's grant")
        return "full" if all(s.redaction == "full" for s in hits) else "masked"

    def _has_column(self, table: str, column: str) -> bool:
        try:
            columns = [d[0] for d in self.hub.money.conn.execute(f"SELECT * FROM {table} LIMIT 0").description]
        except sqlite3.DatabaseError:
            return False
        return column in columns

    def _account_rows(self, data_type: str, account: str | None) -> list[dict]:
        scopes = self._scopes(data_type)
        if not scopes:
            raise AgentDenied(f"no {data_type} grant")
        account = self._resolve_account(account, scopes)
        mask_col = "a.mask" if self._has_column("accounts", "mask") else "NULL AS mask"
        sql = (f"SELECT a.account_id, a.item_id, a.name, a.official_name, a.type, a.subtype, a.updated_at, {mask_col}, "
               "b.current_cents, b.available_cents, b.limit_cents, b.currency, b.fetched_at "
               "FROM accounts a LEFT JOIN balances b ON b.account_id = a.account_id "
               "AND b.fetched_at = (SELECT fetched_at FROM balances WHERE account_id = a.account_id "
               f"ORDER BY {self.hub.money.balance_order()} LIMIT 1) WHERE 1=1")
        args: list = []
        if account:
            sql += " AND a.account_id=?"
            args.append(account)
        clauses, params = [], []
        for s in scopes:
            if s.accounts:
                if account:
                    if account not in s.accounts:
                        continue
                    clauses.append("1=1")
                else:
                    clauses.append(f"a.account_id IN ({','.join('?' for _ in s.accounts)})")
                    params.extend(s.accounts)
            else:
                clauses.append("1=1")
        if not clauses:
            return []
        sql += " AND (" + " OR ".join(clauses) + ")"
        args.extend(params)
        sql += " ORDER BY a.type, a.subtype, a.name"
        out = []
        excluded = self.hub.money.currency_exclusions()
        for row in self.hub.money.conn.execute(sql, tuple(args)):
            item = dict(row)
            if item["account_id"] in excluded:
                item.update(current_cents=None, available_cents=None, limit_cents=None)
            try:
                redaction = self._redaction(scopes, item["account_id"], (item.get("fetched_at") or "")[:10] or None)
            except AgentDenied:
                continue
            out.append({
                "account_id": item["account_id"] if redaction == "full" else self.masked_id(item["account_id"]),
                "mask": item["mask"] if redaction == "full" else mask_account(item["mask"]),
                "type": item["type"], "subtype": item["subtype"],
                "current_cents": item["current_cents"], "available_cents": item["available_cents"],
                "limit_cents": item["limit_cents"], "currency": item["currency"], "fetched_at": item["fetched_at"],
                "redaction": redaction,
                "untrusted": {k: item[k] for k in ("name", "official_name", "item_id") if item.get(k)},
            })
        return out

    def list_accounts(self) -> dict:
        rows = self._account_rows("accounts", None)
        return {"accounts": rows, "count": len(rows)}

    def get_balances(self, account: str | None = None) -> dict:
        rows = self._account_rows("balances", account)
        total = sum((r.get("current_cents") or 0) for r in rows if r.get("type") == "depository")
        total -= sum((r.get("current_cents") or 0) for r in rows if r.get("type") == "credit")
        return {"balances": rows, "count": len(rows), "net_worth_cents": total}

    def _transaction_where(self, scopes: list, account: str | None, date_from: str | None, date_to: str | None,
                           text: str | None, category: str | None = None) -> tuple[str, list]:
        clauses, params = [], []
        for s in scopes:
            parts, p = [], []
            if account:
                if s.accounts and account not in s.accounts:
                    continue
                parts.append("account_id=?")
                p.append(account)
            elif s.accounts:
                parts.append(f"account_id IN ({','.join('?' for _ in s.accounts)})")
                p.extend(s.accounts)
            start, end, ok = _merge_window(date_from, date_to, s.date_from, s.date_to)
            if not ok:
                continue
            if start:
                parts.append("date>=?")
                p.append(start)
            if end:
                parts.append("date<=?")
                p.append(end)
            clauses.append("(" + (" AND ".join(parts) if parts else "1=1") + ")")
            params.extend(p)
        if not clauses:
            return "", []
        where = USABLE + " AND (" + " OR ".join(clauses) + ")"
        if category:
            clause, extra = self._category_clause(category)
            where += " AND " + clause
            params.extend(extra)
        if text:
            where += " AND (name LIKE ? ESCAPE '\\' OR merchant_name LIKE ? ESCAPE '\\')"
            pattern = _like(text)
            params.extend((pattern, pattern))
        return where, params

    def _transaction_sql(self, scopes: list, account: str | None, date_from: str | None, date_to: str | None,
                         text: str | None, limit: int | None, category: str | None = None) -> tuple[str, list]:
        where, params = self._transaction_where(scopes, account, date_from, date_to, text, category)
        if not where:
            return "", []
        sql = ("SELECT transaction_id, account_id, date, -amount_cents AS amount_cents, currency, name, merchant_name, pending, "
               "category_primary, category_detailed, payment_channel, updated_at FROM transactions WHERE " + where +
               " ORDER BY date DESC, transaction_id")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        return sql, params

    def _category_expr(self) -> tuple[str, list]:
        parts, params = [], []
        for prefix, node in PLAID_MAP:
            parts.append("WHEN category_detailed LIKE ? OR category_primary = ? THEN ?")
            params.extend((prefix + "%", prefix, node if node in self.tax.nodes else "other"))
        return "CASE " + " ".join(parts) + " ELSE 'other' END", params

    def _category_clause(self, category: str) -> tuple[str, list]:
        wanted = self.tax.normalise(category)
        nodes = sorted(set(self.tax.descendants(wanted))) if wanted in self.tax.nodes else [wanted]
        expr, params = self._category_expr()
        return expr + " IN (" + ",".join("?" for _ in nodes) + ")", params + nodes

    def _group_expr(self, group: str) -> tuple[str, list]:
        if group == "day":
            return "date", []
        if group == "week":
            return "date(date, 'weekday 0', '-6 days')", []
        if group == "month":
            return "substr(date,1,7)", []
        return self._category_expr()

    def transaction_summary(self, account: str | None = None, date_from: str | None = None,
                            date_to: str | None = None, category: str | None = None,
                            group: str | None = None, metric: str = "sum") -> dict:
        if metric not in ("sum", "count"):
            raise AgentInputError("metric must be sum or count")
        if group not in (None, "day", "week", "month", "category"):
            raise AgentInputError("group must be day, week, month or category")
        if category is not None and (not isinstance(category, str) or not category.strip() or len(category) > 80):
            raise AgentInputError("category must be text of at most 80 characters")
        start = _day(date_from, "from")
        end = _day(date_to, "to")
        if start and end and start > end:
            raise AgentInputError("from is after to")
        scopes = self._scopes("transactions")
        if not scopes:
            raise AgentDenied("no transactions read grant")
        account = self._resolve_account(account, scopes)
        where, params = self._transaction_where(scopes, account, start, end, None, category)
        if not where:
            return {"count": 0, "value": 0, "groups": []}
        if self.hub.money.conn.execute(
                "SELECT 1 FROM transactions WHERE (" + where + ") AND currency IS NOT 'USD' LIMIT 1", tuple(params)).fetchone():
            raise AgentInputError("Totals need transactions in USD. Choose a USD account.")
        count, total = self.hub.money.conn.execute(
            "SELECT count(*), COALESCE(SUM(-amount_cents),0) FROM transactions WHERE " + where,
            tuple(params)).fetchone()
        groups = []
        if group:
            expr, extra = self._group_expr(group)
            rows = self.hub.money.conn.execute(
                "SELECT " + expr + " AS k, count(*) AS n, COALESCE(SUM(-amount_cents),0) AS total "
                "FROM transactions WHERE " + where + " GROUP BY k ORDER BY k", tuple(extra + params))
            groups = [{"key": row["k"], "value": row["total"] if metric == "sum" else row["n"], "count": row["n"]}
                      for row in rows]
        return {"count": count, "value": total if metric == "sum" else count, "groups": groups}

    def _rows(self, account: str | None, date_from: str | None, date_to: str | None,
              text: str | None = None, limit: int | None = None, data_type: str = "transactions") -> list[dict]:
        scopes = self._scopes(data_type)
        if not scopes:
            raise AgentDenied(f"no {data_type} grant")
        account = self._resolve_account(account, scopes)
        sql, params = self._transaction_sql(scopes, account, date_from, date_to, text, limit)
        if not sql:
            return []
        raw = [dict(r) for r in self.hub.money.conn.execute(sql, tuple(params))]
        if any(r.get("currency") != "USD" for r in raw):
            raise AgentInputError("Totals need transactions in USD. Choose a USD account.")
        if not raw:
            return []
        ids = [r["transaction_id"] for r in raw]
        marks = ",".join("?" for _ in ids)
        merchants = {r["merchant_key"]: r for r in hubdb.rows(self.hub.hub, "SELECT * FROM merchants")}
        overrides = {r["transaction_id"]: dict(r) for r in self.hub.hub.execute(
            f"SELECT * FROM txn_overrides WHERE transaction_id IN ({marks})", tuple(ids))}
        splits: dict[str, list[dict]] = {}
        for p in self.hub.hub.execute(f"SELECT * FROM txn_splits WHERE transaction_id IN ({marks}) ORDER BY transaction_id, part", tuple(ids)):
            splits.setdefault(p["transaction_id"], []).append(dict(p))
        rules = hubdb.rows(self.hub.hub, "SELECT * FROM rules ORDER BY id")
        txns = engine.apply_overlays(raw, merchants, overrides, rules, self.tax, self._receipt_cats())
        txns = engine.apply_splits(txns, splits, self.tax)
        return txns

    def _txn_view(self, row: dict, scopes: list) -> dict:
        redaction = self._redaction(scopes, row.get("account_id"), row.get("date"))
        account = row.get("account_id")
        return {
            "id": row["transaction_id"], "account_id": account if redaction == "full" else self.masked_id(account),
            "date": row["date"], "amount_cents": row["amount_cents"], "currency": row.get("currency"),
            "category": row.get("category"), "category_path": self.tax.path(row.get("category")) if row.get("category") in self.tax.nodes else row.get("category"),
            "role": row.get("role"), "pending": bool(row.get("pending")), "confirmed": bool(row.get("confirmed")),
            "spend": engine.is_spend(row), "split_of": row.get("split_of"), "redaction": redaction,
            "untrusted": {k: row.get(k) for k in ("merchant", "name", "merchant_name", "note") if row.get(k)},
        }

    def assert_transaction(self, transaction_id: str) -> None:
        if not isinstance(transaction_id, str) or not transaction_id or len(transaction_id) > 200:
            raise AgentInputError("transaction_id must be text of at most 200 characters")
        row = self.hub.money.conn.execute(
            "SELECT account_id, date FROM transactions WHERE transaction_id=?", (transaction_id,)).fetchone()
        if row is None:
            raise AgentInputError("no such transaction")
        scopes = self._scopes_for("transactions", "write")
        if not scopes:
            raise AgentDenied("no transactions write grant")
        self._redaction(scopes, row["account_id"], row["date"])

    def search_transactions(self, query: str | None = None, account: str | None = None,
                            date_from: str | None = None, date_to: str | None = None, limit: int = 100,
                            category: str | None = None) -> dict:
        if query is not None and (not isinstance(query, str) or len(query) > 200):
            raise AgentInputError("query must be text of at most 200 characters")
        if category is not None and (not isinstance(category, str) or not category.strip() or len(category) > 80):
            raise AgentInputError("category must be text of at most 80 characters")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise AgentInputError("limit must be a whole number from 1 to 500")
        start = _day(date_from, "from")
        end = _day(date_to, "to")
        if start and end and start > end:
            raise AgentInputError("from is after to")
        scopes = self._scopes("transactions")
        if not scopes:
            raise AgentDenied("no transactions read grant")
        account = self._resolve_account(account, scopes)
        sql, params = self._transaction_sql(scopes, account, start, end, (query or "").strip() or None, None, category)
        if not sql:
            return {"items": [], "count": 0, "truncated": False}
        raw = [dict(r) for r in self.hub.money.conn.execute(sql, tuple(params))]
        total = len(raw)
        if total > limit:
            raw = raw[:limit]
        marks = ",".join("?" for _ in raw) or "''"
        ids = [r["transaction_id"] for r in raw]
        merchants = {r["merchant_key"]: r for r in hubdb.rows(self.hub.hub, "SELECT * FROM merchants")}
        overrides = {r["transaction_id"]: dict(r) for r in self.hub.hub.execute(
            f"SELECT * FROM txn_overrides WHERE transaction_id IN ({marks})", tuple(ids))}
        splits: dict[str, list[dict]] = {}
        for p in self.hub.hub.execute(f"SELECT * FROM txn_splits WHERE transaction_id IN ({marks}) ORDER BY transaction_id, part", tuple(ids)):
            splits.setdefault(p["transaction_id"], []).append(dict(p))
        rules = hubdb.rows(self.hub.hub, "SELECT * FROM rules ORDER BY id")
        txns = engine.apply_splits(engine.apply_overlays(raw, merchants, overrides, rules, self.tax, self._receipt_cats()), splits, self.tax)
        items = [self._txn_view(t, scopes) for t in txns]
        out = {"items": items, "count": len(items), "total": total, "truncated": total > len(items)}
        notes = {i["untrusted"].get("merchant") for i in items if i["untrusted"].get("merchant")}
        if notes:
            out["untrusted"] = {"merchant_names": sorted(notes)}
        return out

    def _bill_scopes(self) -> list:
        return self._scopes("bills")

    def list_bills(self) -> dict:
        """The bills the app counts: bills and debt payments seen in the bank, plus bills on your list the bank
        doesn't show. A bill on your list that the bank shows appears once, as the bank's."""
        from .. import bills as billsmod
        scopes = self._bill_scopes()
        if not scopes:
            raise AgentDenied("no bills read grant")
        now = today()
        floor = (now - timedelta(days=800)).isoformat()
        start = max(s.date_from or floor for s in scopes)
        end = min(s.date_to or now.isoformat() for s in scopes)
        txns = []
        for r in self._rows(None, start, end, None, None, "bills"):
            try:
                self._redaction(scopes, r.get("account_id"), r.get("date"))
            except AgentDenied:
                continue
            txns.append(r)
        marks = {r["series_key"]: r for r in hubdb.rows(self.hub.hub, "SELECT * FROM recurring_marks")}
        bill_rows = hubdb.rows(self.hub.hub, "SELECT * FROM bills WHERE active=1 AND state='confirmed' ORDER BY due_day, id")
        recurring, recon = billsmod.project(txns, marks, bill_rows, now)
        items, bank, added = [], [], []
        for r in recurring:
            if not billsmod.bank_bill(r):
                continue
            try:
                redaction = self._redaction(scopes, r.get("account_id"), r.get("last_seen"))
            except AgentDenied:
                continue
            bank.append(r)
            items.append({
                "id": r["series_key"], "origin": "bank", "kind": r["kind"], "cadence": r["cadence"],
                "amount_cents": r["typical_cents"], "variable": bool(r.get("variable")), "due_day": r.get("due_day"),
                "next_date": r.get("next_expected"), "category": r.get("category"), "paid_from": None, "ends_on": None,
                "active": True, "redaction": redaction,
                "untrusted": {"label": r["merchant"]} if r.get("merchant") else {},
            })
        for b in recon["bills"]:
            if not billsmod.added_bill(b, now.isoformat()):
                continue
            try:
                redaction = self._redaction(scopes, None, b.get("next_date") or (b.get("created_at") or "")[:10] or None)
            except AgentDenied:
                continue
            added.append(b)
            next_date = b.get("next_date") or (engine.next_due(int(b["due_day"]), now).isoformat() if b.get("due_day") else None)
            items.append({
                "id": b["id"], "origin": "list", "kind": b.get("kind") or "bill", "cadence": b.get("cadence") or "monthly",
                "amount_cents": b.get("amount_cents"), "variable": bool(b.get("variable")), "due_day": b.get("due_day"),
                "next_date": next_date, "category": b.get("category"), "paid_from": b.get("paid_from"),
                "ends_on": b.get("ends_on"), "active": True, "redaction": redaction,
                "untrusted": {k: b.get(k) for k in ("label", "note", "source") if b.get(k)},
            })
        items.sort(key=bill_sort_key)
        return {"bills": items, "count": len(items), "monthly_cents": billsmod.bills_total(bank, added)["monthly_cents"]}

    def list_subscriptions(self) -> dict:
        scopes = self._bill_scopes()
        if not scopes:
            raise AgentDenied("no bills read grant")
        if all(s.accounts for s in scopes):
            raise AgentDenied("subscriptions are detected across accounts")
        floor = (today() - timedelta(days=800)).isoformat()
        starts = [s.date_from or floor for s in scopes]
        ends = [s.date_to or today().isoformat() for s in scopes]
        rows = self._rows(None, max(starts), min(ends), None, None, "bills")
        txns = []
        for r in rows:
            try:
                self._redaction(scopes, r.get("account_id"), r.get("date"))
            except AgentDenied:
                continue
            txns.append(r)
        found = engine.detect_recurring(txns, today())
        items = []
        for r in found:
            if not engine.is_subscription(r) or not r.get("active") or not r.get("counted", True):
                continue
            try:
                redaction = self._redaction(scopes, r.get("account_id"), r.get("last_seen"))
            except AgentDenied:
                continue
            items.append({
                "series_key": r["series_key"], "cadence": r["cadence"], "typical_cents": r["typical_cents"],
                "yearly_cents": r["yearly_cents"], "next_expected": r["next_expected"], "last_seen": r["last_seen"],
                "first_seen": r["first_seen"], "occurrences": r["occurrences"], "active": bool(r["active"]),
                "category": r.get("category"),
                "category_path": self.tax.path(r.get("category")) if r.get("category") in self.tax.nodes else r.get("category"),
                "redaction": redaction, "untrusted": {k: r.get(k) for k in ("merchant", "merchant_key") if r.get(k)},
            })
        items.sort(key=lambda x: (-(x["yearly_cents"] or 0), x["series_key"]))
        return {"subscriptions": items, "count": len(items),
                "monthly_cents": sum((i["yearly_cents"] or 0) for i in items) // 12,
                "yearly_cents": sum((i["yearly_cents"] or 0) for i in items)}

    def _whole_household(self) -> None:
        """Safe to spend and the paycheck plan add up every checking account and every bill, so they need balances
        and bills read with no account or date limits: a narrower key would learn totals from outside its grant."""
        for kind in ("balances", "bills"):
            found = self._scopes(kind)
            if not found:
                raise AgentDenied(f"no {kind} read grant")
            if not any(not s.accounts and not s.date_from and not s.date_to for s in found):
                raise AgentDenied("safe to spend counts every account and bill, and this token sees only some")

    def safe_to_spend(self) -> dict:
        """Home's This paycheck card: available on checking minus the bills due before the next payday."""
        self._whole_household()
        s = self.hub.data()["safe"]
        complete = s.get("complete", True) is not False
        return {
            "safe_cents": s.get("safe_cents") if complete else None, "complete": complete,
            "available_cents": s["available_cents"], "bills_cents": s["bills_cents"], "bills_count": s["bills_count"],
            "unknown_bills_count": s.get("unknown_bills_count", 0), "estimates": s.get("estimates", 0),
            "until": s["until"], "payday_known": bool(s["payday_known"]), "payday_source": s.get("payday_source"),
            "bills": [_due(b) for b in s["bills"]], "basis": s["basis"],
        }

    def paycheck_plan(self) -> dict:
        """The Paychecks tab: this paycheck, then each coming payday's pay, bills and what is left."""
        self._whole_household()
        p = self.hub.data()["planner"]
        cur = p["current"]
        complete = cur.get("complete", True) is not False
        return {
            "as_of": p["as_of"], "needs_pay": bool(p["needs_pay"]), "carry": bool(p["carry"]),
            "this_paycheck": {
                "from": cur.get("from"), "until": cur["until"], "now_cents": cur["now_cents"],
                "bills_cents": cur["bills_cents"], "safe_cents": cur["safe_cents"] if complete else None,
                "state": cur["state"], "complete": complete, "estimate": bool(cur["estimate"]),
                "bills": [_planned(r) for r in cur["bills"]],
            },
            "paychecks": [{
                **{k: c.get(k) for k in ("payday", "next_payday", "pay_cents", "carry_in_cents", "start_cents",
                                         "bills_cents", "left_cents", "short_cents", "state")},
                "pay_known": bool(c["pay_known"]), "complete": c.get("complete", True) is not False,
                "estimate": bool(c["estimate"]), "bills": [_planned(r) for r in c["bills"]],
            } for c in p["columns"]],
            "short": p["short"], "basis": p["basis"],
        }

    def _period(self, period: str | None) -> tuple[str, str, str]:
        now = today()
        key = (period or "this_month").strip()
        if len(key) == 7:
            try:
                first = date.fromisoformat(key + "-01")
            except ValueError:
                raise AgentInputError("period is this_month, last_month, last_30_days, last_90_days, this_year or YYYY-MM") from None
            if not 1900 <= first.year <= 2999:
                raise AgentInputError("period is this_month, last_month, last_30_days, last_90_days, this_year or YYYY-MM")
            nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
            return key, first.isoformat(), (nxt - timedelta(days=1)).isoformat()
        if key == "this_month":
            start = now.replace(day=1)
            return key, start.isoformat(), now.isoformat()
        if key == "this_week":
            return key, (now - timedelta(days=now.weekday())).isoformat(), now.isoformat()
        if key == "last_month":
            end = now.replace(day=1) - timedelta(days=1)
            return key, end.replace(day=1).isoformat(), end.isoformat()
        if key == "last_30_days":
            return key, (now - timedelta(days=29)).isoformat(), now.isoformat()
        if key == "last_90_days":
            return key, (now - timedelta(days=89)).isoformat(), now.isoformat()
        if key == "this_year":
            return key, now.replace(month=1, day=1).isoformat(), now.isoformat()
        raise AgentInputError("period is this_month, last_month, last_30_days, last_90_days, this_year or YYYY-MM")

    def spending_summary(self, period: str | None = None, *, include_counts: bool = False) -> dict:
        key, start, end = self._period(period)
        scopes = self._scopes("transactions")
        if not scopes:
            raise AgentDenied("no transactions read grant")
        rows = self._rows(None, start, end, None, None, "transactions")
        buckets: dict[str, int] = {}
        category_counts: dict[str, int] = {}
        total = income = count = 0
        lows, highs = [], []
        for r in rows:
            try:
                redaction = self._redaction(scopes, r.get("account_id"), r.get("date"))
            except AgentDenied:
                continue
            lows.append(r["date"])
            highs.append(r["date"])
            amount = r["amount_cents"]
            if amount > 0:
                income += amount
                continue
            if not engine.is_spend(r):
                continue
            cat = self.tax.normalise(r.get("category") or "other")
            root = (self.tax.ancestors(cat) or [cat])[0]
            buckets[root] = buckets.get(root, 0) + (-amount)
            category_counts[root] = category_counts.get(root, 0) + 1
            total += -amount
            count += 1
        by_category = [{"category": k, "path": self.tax.path(k), "label": self.tax.label(k), "amount_cents": v}
                       for k, v in sorted(buckets.items(), key=lambda kv: (-kv[1], kv[0]))]
        if include_counts:
            for row in by_category:
                row["transaction_count"] = category_counts[row["category"]]
        out = {"period": key, "from": start, "to": end, "total_cents": total,
               "income_cents": income, "transaction_count": count, "by_category": by_category,
               "observed_from": min(lows) if lows else None, "observed_to": max(highs) if highs else None}
        return out
