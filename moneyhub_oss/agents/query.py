from __future__ import annotations

import os
import sqlite3
from datetime import date, datetime, timedelta

from .. import engine, hubdb, ledger, periods
from ..entries import ENTRY_ACCOUNT
from ..search import plain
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


def bill_sort_key(item: dict, date_key: str = "next_date") -> tuple:
    """Date, then list bills by number, then bank bills by key."""
    i = item["id"]
    return (item.get(date_key) or "9999-12-31", i if isinstance(i, int) else 0, i if isinstance(i, str) else "")


def _listed_on(b: dict) -> str | None:
    """The day a grant's dates are checked against for a bill the person added."""
    return b.get("next_date") or (b.get("created_at") or "")[:10] or None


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
        if account == ENTRY_ACCOUNT:
            return account
        if not hasattr(self, "_ids"):
            self._ids = self._known_accounts()
        return alias_account(account, self._ids)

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
        owed = {a["account_id"]: a["current_cents"] for a in self.hub.money.accounts() if a.get("owed_unsigned")}
        for row in self.hub.money.conn.execute(sql, tuple(args)):
            item = dict(row)
            item["current_cents"] = owed.get(item["account_id"], item["current_cents"])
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
        return {"balances": rows, "count": len(rows), "net_worth_cents": engine.net_worth(rows)["total_cents"]}

    def _finished(self) -> list[dict]:
        if not hasattr(self, "_all"):
            app = getattr(self.hub, "data", None)  # the running app keeps its rows until something changes; a quick command has none
            parts = [app()["txns"]] if app else []
            for outside in [False] * (not app) + [True] * bool(self.hub.money.currency_exclusions()):
                parts.append(ledger.build(self.hub.money, self.hub.hub, today(), outside)["txns"])
            self._all = sorted((t for p in parts for t in p), key=lambda t: t["date"], reverse=True)
        return self._all

    def _rows(self, data_type: str, account: str | None = None, date_from: str | None = None, date_to: str | None = None,
              text: str | None = None, category: str | None = None) -> list[dict]:
        """The app's finished rows that this grant and these filters cover, newest first."""
        if category is not None and (not isinstance(category, str) or not category.strip() or len(category) > 80):
            raise AgentInputError("category must be text of at most 80 characters")
        start = _day(date_from, "from")
        end = _day(date_to, "to")
        if start and end and start > end:
            raise AgentInputError("from is after to")
        scopes = self._scopes(data_type)
        if not scopes:
            raise AgentDenied(f"no {data_type} read grant")
        account = self._resolve_account(account, scopes)
        wanted = self.tax.normalise(category) if category else None
        nodes = set(self.tax.descendants(wanted)) if wanted in self.tax.nodes else {wanted}
        text = plain((text or "").strip())

        def covered(r: dict) -> bool:
            return any((not s.accounts or r["account_id"] in s.accounts) and (s.date_from or "") <= r["date"] <= (s.date_to or "9999-12-31")
                       for s in scopes)
        return [r for r in self._finished() if (not account or r["account_id"] == account) and (start or "") <= r["date"] <= (end or "9999-12-31")
                and (not wanted or r["category"] in nodes) and (not text or text in plain(r["name"] or "") or text in plain(r["merchant_name"] or ""))
                and covered(r)]

    def _dollar_rows(self, data_type: str, account: str | None = None, date_from: str | None = None, date_to: str | None = None,
                     category: str | None = None) -> list[dict]:
        """The same rows without the ones the app's totals leave out: charges and accounts not in US dollars."""
        rows = self._rows(data_type, account, date_from, date_to, None, category)
        other = self.hub.money.currency_exclusions()
        if _account_id(account) in other:
            raise AgentInputError("Totals need transactions in USD. Choose a USD account.")
        return [r for r in rows if r["currency"] == "USD" and r["account_id"] not in other]

    def transaction_summary(self, account: str | None = None, date_from: str | None = None,
                            date_to: str | None = None, category: str | None = None,
                            group: str | None = None, metric: str = "sum") -> dict:
        if metric not in ("sum", "count"):
            raise AgentInputError("metric must be sum or count")
        if group not in (None, "day", "week", "month", "category"):
            raise AgentInputError("group must be day, week, month or category")
        rows = self._card_rows(account, date_from, date_to, category)
        total = sum(r["amount_cents"] for r in rows)
        groups: dict[str, list[int]] = {}
        for r in rows if group else ():
            day = date.fromisoformat(r["date"])
            key = {"day": r["date"], "week": (day - timedelta(days=day.weekday())).isoformat(), "month": r["date"][:7], "category": r["category"]}[group]
            groups.setdefault(key, []).append(r["amount_cents"])
        return {"count": len(rows), "value": total if metric == "sum" else len(rows),
                "groups": [{"key": k, "value": sum(v) if metric == "sum" else len(v), "count": len(v)} for k, v in sorted(groups.items())]}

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

    def _card_rows(self, account, date_from, date_to, category) -> list[dict]:
        """The charges a page card lists and adds up."""
        return engine.counting(self._dollar_rows("transactions", account, date_from, date_to, category))

    def search_transactions(self, query: str | None = None, account: str | None = None,
                            date_from: str | None = None, date_to: str | None = None, limit: int = 100,
                            category: str | None = None, card: bool = False) -> dict:
        if query is not None and (not isinstance(query, str) or len(query) > 200):
            raise AgentInputError("query must be text of at most 200 characters")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
            raise AgentInputError("limit must be a whole number from 1 to 500")
        rows = self._card_rows(account, date_from, date_to, category) if card else self._rows("transactions", account, date_from, date_to, query, category)
        scopes = self._scopes("transactions")
        total, txns = len(rows), rows[:limit]
        items = [self._txn_view(t, scopes) for t in txns]
        out = {"items": items, "count": len(items), "total": total, "truncated": total > len(items)}
        notes = {i["untrusted"].get("merchant") for i in items if i["untrusted"].get("merchant")}
        if notes:
            out["untrusted"] = {"merchant_names": sorted(notes)}
        return out

    def _bill_scopes(self) -> list:
        return self._scopes("bills")

    def _projected(self, scopes: list) -> tuple[list[dict], dict]:
        """The app's recurring charges and bill list, with the person's answers, over the rows this grant covers."""
        from .. import bills as billsmod
        now = today()
        start = max((s.date_from for s in scopes if s.date_from), default=None)
        end = min((s.date_to for s in scopes if s.date_to), default=None)
        rows = [] if start and end and start > end else self._dollar_rows("bills", None, start, end)
        # A bill the bank dates ahead stays due until its day, as in the app.
        txns = [r for r in rows if r["role"] != engine.UPCOMING]
        marks = {r["series_key"]: r for r in hubdb.rows(self.hub.hub, "SELECT * FROM recurring_marks")}
        bill_rows = hubdb.rows(self.hub.hub, "SELECT * FROM bills WHERE active=1 AND state='confirmed' ORDER BY due_day, id")
        return billsmod.project(txns, marks, bill_rows, now)

    def list_bills(self) -> dict:
        """The bills the app counts: bills and debt payments seen in the bank, plus bills on your list the bank
        doesn't show. A bill on your list that the bank shows appears once, as the bank's."""
        from .. import bills as billsmod
        scopes = self._bill_scopes()
        if not scopes:
            raise AgentDenied("no bills read grant")
        now = today()
        recurring, recon = self._projected(scopes)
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
                redaction = self._redaction(scopes, None, _listed_on(b))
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
        from .. import bills as billsmod
        scopes = self._bill_scopes()
        if not scopes:
            raise AgentDenied("no bills read grant")
        if all(s.accounts for s in scopes):
            raise AgentDenied("subscriptions are detected across accounts")
        recurring, recon = self._projected(scopes)
        items = []
        for r in recurring:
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
        # Subscriptions the person added that the bank doesn't show, as on the Bills page.
        for b in recon["bills"]:
            if not b.get("keyed") or b.get("matched") or b.get("ended") or b.get("kind") != "subscription":
                continue
            try:
                redaction = self._redaction(scopes, None, _listed_on(b))
            except AgentDenied:
                continue
            known = b.get("amount_cents") is not None
            items.append({
                "series_key": f"bill:{b['id']}", "cadence": billsmod.cadence_of(b), "typical_cents": b.get("amount_cents"),
                "yearly_cents": billsmod.bills_total([], [b])["yearly_cents"] if known else None, "next_expected": b.get("next_expected"),
                "last_seen": b.get("last_charge"), "first_seen": None, "occurrences": 0, "active": True, "category": b.get("category"),
                "category_path": self.tax.path(b.get("category")) if b.get("category") in self.tax.nodes else b.get("category"),
                "redaction": redaction, "untrusted": {"merchant": b["label"]} if b.get("label") else {},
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
        rows = [r for r in self._dollar_rows("transactions", None, start, end) if r["date"] <= today().isoformat()]
        categories, total, income = periods.spent_between(rows, self.tax, date.fromisoformat(start), date.fromisoformat(end), today())
        category_counts: dict[str, int] = {}
        for r in rows:
            if engine.is_spend(r):
                root = (self.tax.ancestors(r["category"]) or [r["category"]])[0]
                category_counts[root] = category_counts.get(root, 0) + 1
        days = [r["date"] for r in rows]
        by_category = [{"category": k, "path": self.tax.path(k), "label": self.tax.label(k), "amount_cents": v}
                       for k, v in categories]
        if include_counts:
            for row in by_category:
                row["transaction_count"] = category_counts[row["category"]]
        left_out = sum(1 for a in self.hub.money.accounts() if a.get("currency_excluded")
                       and any(not s.accounts or a["account_id"] in s.accounts for s in self._scopes("transactions")))
        out = {"period": key, "from": start, "to": end, "total_cents": total,
               "income_cents": income, "transaction_count": sum(category_counts.values()), "accounts_left_out": left_out, "by_category": by_category,
               "observed_from": min(days, default=None), "observed_to": max(days, default=None)}
        return out
