from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import backup, bills as billsmod, catbars, connections as conns, engine, entries as entriesmod, folders as foldersmod, hubdb, ledger, notify, paysuggest, periods as periodsmod, planner as plannermod, plugins as pluginmod, search as searchmod, statements, syncer, trials as trialsmod, webpush
from .agents import audit as agent_audit, scopes as agent_scopes, tokens as agent_tokens
from .config import Config
from .receipts import categorize as rcat, match as rmatch, store as rstore, upload as rupload
from .source import MoneySource, mend
from .taxonomy import OUTFLOW_ROLES, PLAID_MAP, ROLES, ROLE_LABEL, slug

SERIES_KINDS = billsmod.SERIES_KINDS
KEPT = 200  # the answers of the newest saves that came with a key, one row each in settings
# They repeat what the person typed, also what was deleted since, so none stays longer than a day.
OLD = "DELETE FROM settings WHERE key LIKE 'once:%' AND value < strftime('%Y-%m-%dT%H:%M:%S','now','-1 day')"
FOLDER_KEYS = {"name", "slug", "kind", "ref", "mode", "slugs"}
FB_KEYS = {"target", "id", "action", "scope", "category", "parts", "check_key", "bill_id", "note", "pattern", "field"} | FOLDER_KEYS
FB_ACTIONS = {
    "txn": ("confirm", "category", "transfer", "ignore", "refund", "split", "unsplit", "note"),
    "merchant": ("confirm", "category", "transfer", "ignore"),
    "series": ("bill", "not_bill", "subscription", "cancelled", "keep"),
    "bill": ("card", "elsewhere", "remove"),
    "item": ("category",),
    "receipt": ("link", "keep_mine", "none", "unlink", "keep_photo"),
    "statement": ("map", "not_tracked", "new"),
    "folder": foldersmod.ACTIONS,
    "rule": ("create",),
}
SNAP_KEYS = {"merchants": "merchant_key", "txn_overrides": "transaction_id", "txn_splits": "transaction_id",
             "recurring_marks": "series_key", "bills": "id", "check_marks": "key",
             "item_rules": "id", "receipt_items": "receipt_id",
             "receipts": "id", "receipt_links": "receipt_id", "receipt_aliases": "receipt_id",
             "settings": "key", "folders": "id", "folder_members": "folder_id", "rules": "id"}
ITEM_SCOPES = ("this", "store", "everywhere")
RECEIPT_TOKEN_DAY_LIMIT = 30
RECEIPT_COOKIE_DAY_LIMIT = 200
RECEIPT_SESSION_S = 180
RECEIPT_MAX_SHOTS = 6
RECEIPT_MAX_TOKENS = 10


class ApiError(Exception):
    def __init__(self, status: int, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


def _str(body: dict, key: str, max_len: int = 200) -> str | None:
    v = body.get(key)
    if v is None:
        return None
    if not isinstance(v, str):
        raise ApiError(400, f"{key} must be a string")
    return v[:max_len]


def _int(body: dict, key: str, required: bool = False) -> int | None:
    v = body.get(key)
    if v is None:
        if required:
            raise ApiError(400, f"{key} required")
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        raise ApiError(400, f"{key} must be a number")
    try:
        v = int(v)
    except (TypeError, ValueError, OverflowError):
        raise ApiError(400, f"{key} must be a number")
    if abs(v) > 10**13:
        raise ApiError(400, f"{key} out of range")
    return v


def _qint(q: dict, key: str, default: int) -> int:
    v = q.get(key)
    if v in (None, ""):
        return default
    try:
        return int(v)
    except ValueError:
        raise ApiError(400, f"{key} must be a number")


def _agent_token_view(item: dict) -> dict:
    out = {k: v for k, v in item.items() if k != "scopes"}
    out["scopes"] = [s.as_dict() for s in item["scopes"].scopes]
    return out


def _agent_grant(raw):
    if not isinstance(raw, list) or not raw:
        raise ApiError(400, "scopes must be a non-empty list")
    try:
        return agent_scopes.Grant.of(*(agent_scopes.parse(item) for item in raw))
    except (agent_scopes.ScopeError, KeyError, TypeError) as exc:
        raise ApiError(400, str(exc)) from None


def _agent_ttl(body: dict):
    raw = body.get("ttl_days", agent_tokens.DEFAULT_TTL_DAYS)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ApiError(400, "ttl_days must be a whole number of days, or null")
    if not 1 <= raw <= 3650:
        raise ApiError(400, "ttl_days must be between 1 and 3650")
    return raw


def _date(body: dict, key: str) -> str | None:
    v = _str(body, key, 10)
    if not v:
        return None
    try:
        return date.fromisoformat(v).isoformat()
    except ValueError:
        raise ApiError(400, f"{key} must be YYYY-MM-DD")


def _month(v: str | None, default: str) -> str:
    v = v or default
    if not re.fullmatch(r"\d{4}-\d{2}", v):
        raise ApiError(400, "bad month")
    return v


def _today() -> date:
    override = os.environ.get("MONEYHUB_TODAY")
    return date.fromisoformat(override) if override else date.today()


def _tags(raw: str | None) -> list[str]:
    return [t for t in (raw or "").split(",") if t]


_ISO = re.compile(r"\d{4}-\d{2}-\d{2}")
# An Undo puts back old values, so it stops when they were changed after what it undoes.
CHANGED = "it was changed again since, so this can't be undone"
CONFIRMS = ("state", "amount_cents", "trial_state", "trial_ends_on")
_TAG = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")


def _iso_ok(v: str) -> bool:
    try:
        date.fromisoformat(v)
        return True
    except ValueError:
        return False


def _keyed_fields(body: dict, row: dict) -> dict:
    out = {}
    if "kind" in body:
        k = _str(body, "kind")
        if k not in (None, "", *billsmod.KEYED_KINDS):
            raise ApiError(400, "bad kind")
        out["kind"] = k or None
    if "cadence" in body:
        c = _str(body, "cadence")
        if c not in (None, "", *billsmod.KEYED_CADENCES):
            raise ApiError(400, "bad cadence")
        out["cadence"] = c or None
    for f in ("next_date", "ends_on"):
        if f in body:
            v = _str(body, f)
            if v:
                if not _ISO.fullmatch(v):
                    raise ApiError(400, f"bad {f}")
                try:
                    date.fromisoformat(v)
                except ValueError:
                    raise ApiError(400, f"bad {f}") from None
            out[f] = v or None
    if "trial_ends_on" in body:
        v = _str(body, "trial_ends_on")
        if v and not (_ISO.fullmatch(v) and _iso_ok(v)):
            raise ApiError(400, "bad trial_ends_on")
        out["trial_ends_on"] = v or None
    if "trial" in body:
        if not isinstance(body["trial"], bool):
            raise ApiError(400, "trial: true or false")
        if not body["trial"]:
            out["trial_state"], out["trial_ends_on"] = None, None
        elif row.get("trial_state") not in ("confirmed", "cancelled", "converted"):
            out["trial_state"] = "confirmed"
    ts = out.get("trial_state", row.get("trial_state"))
    if ts and not out.get("trial_ends_on", row.get("trial_ends_on")):
        raise ApiError(400, "a free trial needs the day it ends")
    if out.get("trial_state") == "confirmed" and out.get("trial_ends_on") and "next_date" not in body and not row.get("next_date"):
        out["next_date"] = out["trial_ends_on"]
    if "tags" in body:
        raw = body.get("tags")
        tags = raw if isinstance(raw, list) else (str(raw or "").split(","))
        tags = [str(t).strip().lower() for t in tags if str(t).strip()]
        if len(tags) > 8 or any(not _TAG.fullmatch(t) for t in tags):
            raise ApiError(400, "bad tags")
        out["tags"] = ",".join(dict.fromkeys(tags)) or None
    return out


class Hub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.money = MoneySource(cfg.bank_db)
        self.hub = hubdb.open_hub(cfg.hub_db)
        hubdb.seed_taxonomy(self.hub)
        foldersmod.seed_starters(self.hub, hubdb.load_taxonomy(self.hub))
        self.hub.execute(OLD)
        self.plugins = pluginmod.load(cfg.plugins)
        self.lock = threading.RLock()
        self._version = 0
        self._cache: tuple | None = None
        self._agent_audit = threading.local()

    def close(self) -> None:
        self.money.close()
        self.hub.close()

    @contextmanager
    def _tx(self):
        """All of it or nothing, also when the program is stopped half way."""
        if self.hub.in_transaction:
            yield
            return
        self.hub.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.hub.execute("COMMIT")
        except BaseException:
            if self.hub.in_transaction:  # a full disk ends it by itself
                self.hub.execute("ROLLBACK")
            raise
        finally:
            self._bump()

    def _fresh_money(self, ino: int | None = None) -> None:
        if ino is None:
            try:
                ino = Path(self.cfg.bank_db).stat().st_ino
            except OSError:
                ino = 0
        with self.lock:
            mend(self.cfg.bank_db)
            if self.money.ino != ino:
                self.money.close()
                self.money = MoneySource(self.cfg.bank_db)

    def _bump(self) -> None:
        self._version += 1

    def _agent_audit_row(self, rows: int, write_ref: str | None) -> None:
        hook = getattr(self._agent_audit, "hook", None)
        if hook is not None:
            hook(rows, write_ref)

    def _setting_json(self, key: str, default=None):
        raw = hubdb.get_setting(self.hub, key)
        try:
            return json.loads(raw) if raw else default
        except ValueError:
            return default

    def data(self) -> dict:
        try:
            st = Path(self.cfg.bank_db).stat()
            mtime, ino = st.st_mtime_ns, st.st_ino
        except OSError:
            mtime, ino = 0, 0
        with self.lock:
            self._fresh_money(ino)
            dv = self.hub.execute("PRAGMA data_version").fetchone()[0]
            key = (mtime, ino, self._version, _today().isoformat(), dv)
            if self._cache and self._cache[0] == key:
                return self._cache[1]
            as_of = _today()
            led = ledger.build(self.money, self.hub, as_of)
            tax, merchants, overrides, rules, accounts = led["tax"], led["merchants"], led["overrides"], led["rules"], led["accounts"]
            bank_amounts, entry_rows, entry_match = led["bank_amounts"], led["entries"], led["entry_match"]
            splits, rside, txns = led["splits"], led["receipts"], led["txns"]
            # A bill the bank dates ahead stays due until its day.
            by_today = [t for t in txns if t["role"] != engine.UPCOMING]
            marks = {r["series_key"]: r for r in hubdb.rows(self.hub, "SELECT * FROM recurring_marks")}
            bill_rows = hubdb.rows(self.hub, "SELECT * FROM bills WHERE active=1 AND state='confirmed' ORDER BY due_day, id")
            recurring, recon_bills = billsmod.project(by_today, marks, bill_rows, as_of)
            stmt_rows = statements.load(self.hub)
            statements.attach(recon_bills["bills"], stmt_rows)
            stmt_nt = statements.not_tracked(self.hub)
            stmt_items = statements.open_items(stmt_rows, bill_rows, stmt_nt)
            payday_hint = self._setting_json("paydays")
            paydays = billsmod.confirm_paydays(recurring, payday_hint, as_of)
            hint_date = date.fromisoformat(paydays["next"]) if paydays.get("next") and paydays["source"] == "calendar" else None
            proj, pay, days, plan_n, drifts, rule_rows = self._project(recurring, recon_bills["bills"], by_today, payday_hint, as_of)
            src = next((p["source"] for p in pay["active"] if days and p["key"] in days[0]["series"]), None)
            if paydays.get("source") is None and src == "hand":
                paydays.update(source="hand", next=days[0]["date"], basis="your paycheck, entered by hand")
            safe = engine.safe_to_spend(accounts, recurring, as_of, recon_bills["bills"], payday_hint=hint_date, projection=proj,
                                        next_payday=date.fromisoformat(days[0]["date"]) if days else None,
                                        payday_source={"detected": "deposits", "hand": "hand", "calendar": "calendar"}.get(src))
            carry = hubdb.get_setting(self.hub, plannermod.CARRY_SETTING) != "0"
            plan = plannermod.build(proj, pay, days, safe, drifts, rule_rows, as_of, carry, plan_n)
            ts = engine.true_spend(txns, tax, as_of)
            fdata = foldersmod.evaluate(hubdb.rows(self.hub, "SELECT * FROM folders"), hubdb.rows(self.hub, "SELECT * FROM folder_members"),
                                        txns, tax, recurring, recon_bills["bills"], rules)
            refs = [r["category"] for r in merchants.values() if r.get("category")] + [r["category"] for r in overrides.values() if r.get("category")] \
                + [r["category"] for r in rules if r.get("category")] + [b["category"] for b in hubdb.rows(self.hub, "SELECT category FROM budgets")] \
                + [p["category"] for ps in splits.values() for p in ps] \
                + [r[0] for r in self.hub.execute("SELECT category FROM item_rules UNION ALL SELECT category FROM receipt_items WHERE category IS NOT NULL "
                                                  "UNION ALL SELECT category FROM receipt_links WHERE category IS NOT NULL")] \
                + foldersmod.live_category_refs(fdata)
            history = {a["account_id"]: self.money.balance_history(a["account_id"]) for a in accounts if not a.get("currency_excluded")}
            recon = engine.reconcile(txns, accounts, tax, as_of, ts=ts, safe=safe, referenced_categories=refs,
                                     history=history, recurring=recurring, bank_amounts=bank_amounts,
                                     receipts={**rside, "splits": [p for ps in splits.values() for p in ps]},
                                     statements={"billers": {s["biller_key"] for s in stmt_rows}, "not_tracked": stmt_nt,
                                                 "bill_keys": [b["statement_key"] for b in bill_rows if b.get("statement_key")],
                                                 "open": [i["biller_key"] for i in stmt_items]},
                                     folders=fdata, planner={"projection": proj, "plan": plan, "safe": safe})
            self._store_reconcile(recon, key)
            d = {"txns": txns, "accounts": accounts, "recurring": recurring, "as_of": as_of, "tax": tax, "merchants": merchants,
                 "sync": self.money.sync_status(), "bills": recon_bills, "paydays": paydays, "safe": safe, "ts": ts, "reconcile": recon,
                 "bank_amounts": bank_amounts, "splits": splits, "statement_items": stmt_items, "folders": fdata, "rules": rules,
                 "entries": entry_rows, "entry_match": entry_match, "projection": proj, "planner": plan, "pay": pay, "series_rules": rule_rows}
            self._cache = (key, d)
            return d

    def _project(self, recurring: list[dict], listed: list[dict], txns: list[dict], payday_hint: dict | None, as_of: date) -> tuple:
        rule_rows = hubdb.rows(self.hub, "SELECT * FROM series_rules ORDER BY id")
        pay = plannermod.pay_series(recurring, txns, hubdb.rows(self.hub, "SELECT * FROM pay_series ORDER BY id"), payday_hint, as_of)
        series = plannermod.bill_series(recurring, listed, as_of) + [p for p in pay["series"] if p.get("next")]
        proj = engine.project(series, rule_rows, as_of, as_of + timedelta(days=plannermod.HORIZON_DAYS))
        known = {r["series_key"] for r in recurring} | {f"bill:{b['id']}" for b in listed if b.get("id") is not None} | {p["key"] for p in pay["series"]}
        proj["unresolved"] = [r["id"] for r in rule_rows if not r.get("undone_at") and r["series_key"] not in known]
        days = plannermod.paydays(proj, pay["active"], as_of)
        n = plannermod.column_count(days, as_of)
        plannermod.assign(proj, days, as_of, n)
        drifts = plannermod.drift(recurring, proj, plannermod.last_charges(txns), as_of)
        plannermod.mark_drift(proj, drifts)
        plannermod.overlay(recurring, listed, proj, as_of)
        return proj, pay, days, n, drifts, rule_rows

    def _receipt_side(self) -> dict:
        return rmatch.side(self.hub)

    def _store_reconcile(self, recon: dict, key: tuple) -> None:
        last = self._setting_json("reconcile.last") or {}
        stamp = f"{key[0]}:{key[1]}"
        if last.get("store") == stamp and last.get("ok") == recon["ok"]:
            return
        hubdb.set_setting(self.hub, "reconcile.last", json.dumps({"store": stamp, "ok": recon["ok"], "at": hubdb.now(),
                                                                   "failed": [c["id"] for c in recon["checks"] if not c["ok"]]}))

    def meta(self) -> dict:
        s = self.money.sync_status()
        stale_h = None
        stamp = s.get("last_ok_at") or s.get("last_sync_at")
        if stamp:
            try:
                dt = datetime.fromisoformat(stamp)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                stale_h = (datetime.now(timezone.utc) - dt).total_seconds() / 3600
            except ValueError:
                stale_h = None
        tax = hubdb.load_taxonomy(self.hub)
        last = self._setting_json("reconcile.last") or {}
        return {"as_of": stamp, "age_hours": round(stale_h, 1) if stale_h is not None else None,
                "stale": stale_h is None or stale_h > self.cfg.stale_hours, "sync_ok": s.get("last_sync_ok"),
                "error": s.get("error_code"), "institution": s.get("institution"), "transactions": s.get("transactions"),
                "currency_excluded_count": len(self.money.currency_exclusions()),
                "failing_banks": self.money.failing_banks(),
                "unusable_count": self.money.unusable_count(),
                "today": _today().isoformat(),
                "categories": tax.as_list(), "roles": [{"id": r, "label": ROLE_LABEL[r]} for r in ROLES],
                "sync": syncer.state(self.hub), "checks_ok": last.get("ok"), "checks_at": last.get("at"),
                "receipts": bool(self.cfg.receipts),
                "backup": backup.health(self.cfg.data_dir)}

    def home(self, q: dict | None = None) -> dict:
        q = q or {}
        d = self.data()
        as_of = d["as_of"]
        accounts, txns, rec, tax = d["accounts"], d["txns"], d["recurring"], d["tax"]
        sts = d["safe"]
        nw = engine.net_worth(accounts)
        cash_hist = self._cash_history(accounts, txns, as_of, 90)
        month = as_of.isoformat()[:7]
        budgets = hubdb.rows(self.hub, "SELECT * FROM budget_versions")
        plan = engine.plan_month(txns, budgets, month, tax) if budgets else None
        if plan and not plan["rows"]:
            plan = None
        upcoming = _upcoming(rec)
        ins = engine.insights(txns, rec, accounts, as_of, tax, d["ts"], sts, self._counted_subs(d))
        checks = self.checks()
        changed = self._changed(d, q.get("since"))
        action = self._action(d, checks, sts)
        tot = d["ts"]["totals"]
        tomorrow = engine.bills_on(as_of + timedelta(days=1), as_of, rec, d["bills"]["bills"], sts, projection=d["projection"])
        monday = as_of - timedelta(days=as_of.weekday())
        return {
            "safe": sts,
            "balance": engine.checking_balance(accounts, txns),
            "net_worth": nw,
            "cash_history": cash_hist,
            "net_worth_history": self._net_worth_history(accounts, txns, as_of, 90),
            "daily": periodsmod.daily_cumulative(txns, tax, as_of),
            "month": {"month": month, "day": as_of.day, "days": tot["days"],
                      "spent_cents": tot["this_month_cents"], "typical_cents": tot["typical_cents"], "projection_cents": tot["projection_cents"],
                      "planned_cents": plan["planned_cents"] if plan else None,
                      "left_cents": plan["left_cents"] if plan else None, "has_plan": bool(plan), "basis": d["ts"]["basis"]},
            "upcoming": [{"series_key": r["series_key"], "merchant": r["merchant"], "merchant_key": r["merchant_key"], "date": r["next_expected"],
                          "amount_cents": _next_cents(r), "kind": r["kind"], "variable": r["variable"], "late": r.get("late"), "status": r.get("status"),
                          **_proj_fields(r)} for r in upcoming[:4]],
            "payday": d["paydays"],
            "tomorrow": tomorrow,
            "week": engine.spend_between(txns, monday, as_of),
            "insight": ins[0] if ins else None,
            "insights": ins,
            "checks_count": checks["count"],
            "changed": changed,
            "action": action,
            "reconcile": {"ok": d["reconcile"]["ok"], "failed": [c["label"] for c in d["reconcile"]["checks"] if not c["ok"]]},
            "meta": self.meta(),
        }

    def _changed(self, d: dict, since: str | None) -> dict:
        txns = d["txns"]
        if not since:
            return {"since": None, "new_count": 0, "new_cents": 0, "posted_bills": [], "unusual": []}
        try:
            datetime.fromisoformat(since.replace("Z", "+00:00"))
        except ValueError:
            raise ApiError(400, "bad since")
        fresh = [t for t in txns if (t.get("updated_at") or "") > since]
        spend = [t for t in fresh if engine.is_spend(t)]
        series_keys = {r["merchant_key"] for r in d["recurring"] if r["kind"] in ("bill", "subscription", "debt_payment")}
        posted_bills = [{"merchant": t["merchant"], "merchant_key": t["merchant_key"], "amount_cents": t["amount_cents"], "date": t["date"]}
                        for t in spend if t["merchant_key"] in series_keys and not t.get("pending")][:5]
        fresh_ids = {t["transaction_id"] for t in spend}
        unusual = [{"merchant": u["merchant"], "amount_cents": u["amount_cents"], "date": u["date"], "id": u["id"], "why": u["why"]}
                   for u in self.unusual(d, (d["as_of"] - timedelta(days=60)).isoformat()) if u["id"] in fresh_ids]
        return {"since": since, "new_count": len({t.get("split_of") or t["transaction_id"] for t in fresh}), "new_cents": sum(t["amount_cents"] for t in spend),
                "posted_bills": posted_bills, "unusual": unusual[:3]}

    def unusual(self, d: dict, since: str) -> list[dict]:
        return engine.unusual_charges(d["txns"], d["ts"]["nodes"], d["recurring"], since, d["as_of"])

    def _action(self, d: dict, checks: dict, safe: dict) -> dict | None:
        n = len(self._suggested(d))
        if n:
            return {"kind": "subs", "text": f"{n} subscription{'s' if n > 1 else ''} to confirm", "link": "#/bills?view=subs", "count": n}
        if checks["count"]:
            n = checks["count"]
            return {"kind": "checks", "text": f"{n} thing{'s' if n > 1 else ''} to confirm", "link": "#/checks"}
        as_of = d["as_of"]
        soon = [b for b in safe["bills"] if 0 <= (date.fromisoformat(b["date"]) - as_of).days <= 2]
        if soon and safe.get("complete", True):
            b = soon[0]
            when = {0: "today", 1: "tomorrow", 2: "in 2 days"}[(date.fromisoformat(b["date"]) - as_of).days]
            after = engine.cash_after(safe, b["date"])
            return {"kind": "bill", "text": f"{b['merchant']} ({engine._fmt(b['amount_cents'])}) comes out {when}; cash after it is {engine._fmt(after)}" + (" (estimate)" if b.get("estimate") else ""),
                    "link": f"#/merchant?key={b.get('series_key', '').rsplit('|', 1)[0]}" if b.get("series_key") else "#/bills"}
        return None

    def _cash_history(self, accounts, txns, as_of, days):
        total = [0] * days
        labels = None
        for a in accounts:
            if a["type"] != "depository":
                continue
            own = [t for t in txns if t["account_id"] == a["account_id"]]
            hist = engine.daily_balances(a.get("current_cents") or 0, own, as_of, days)
            labels = [h[0] for h in hist]
            for i, h in enumerate(hist):
                total[i] += h[1]
        return [{"date": l, "cents": c} for l, c in zip(labels or [], total)]

    def _net_worth_history(self, accounts, txns, as_of, days):
        total = [0] * days
        labels = None
        for a in accounts:
            own = [t for t in txns if t["account_id"] == a["account_id"]]
            credit_acct = a["type"] in ("credit", "loan")
            hist = engine.daily_balances(a.get("current_cents") or 0, own, as_of, days, credit=credit_acct)
            labels = [h[0] for h in hist]
            for i, h in enumerate(hist):
                total[i] += -h[1] if credit_acct else h[1]
        last = len(total) - 1
        return [{"date": l, "cents": c, "partial": i < last} for i, (l, c) in enumerate(zip(labels or [], total))]

    def _filter(self, items: list[dict], q: dict, tax, names: dict) -> list[dict]:
        text = (q.get("q") or "").strip().lower()
        cat = q.get("category")
        if cat:
            if cat not in tax.nodes:
                raise ApiError(404, "no such category")
            allowed = set(tax.descendants(cat))
            items = [t for t in items if t["category"] in allowed]
        if q.get("role"):
            items = [t for t in items if q["role"] in (t.get("role"), t.get("role") == engine.UPCOMING and tax.role(t["category"]))]
        if q.get("account"):
            items = [t for t in items if t["account_id"] == q["account"]]
        if q.get("month"):
            items = [t for t in items if t["date"][:7] == q["month"]]
        for k, keep in (("from", lambda t, v: t["date"] >= v), ("to", lambda t, v: t["date"] <= v)):
            if q.get(k):
                try:
                    v = date.fromisoformat(q[k]).isoformat()
                except ValueError:
                    raise ApiError(400, f"{k} must be YYYY-MM-DD")
                items = [t for t in items if keep(t, v)]
        if q.get("merchant"):
            items = [t for t in items if t["merchant_key"] == q["merchant"]]
        if q.get("pending") == "1":
            items = [t for t in items if t["pending"]]
        if q.get("uncategorized") == "1":
            items = [t for t in items if t["category"] == "other"]
        if q.get("unconfirmed") == "1":
            items = [t for t in items if not t.get("confirmed")]
        if text:
            find = searchmod.Search(text)

            def hit(t):
                account = names.get(t["account_id"]) or ("Your entries" if t["account_id"] == entriesmod.ENTRY_ACCOUNT else "")
                hay = f"{t['merchant']} {t.get('name') or ''} {t.get('merchant_name') or ''} {tax.path(t['category'])} {t.get('note') or ''} {' '.join(t.get('tags') or [])}\n{account}"
                return find.hit(t["date"], t["amount_cents"], searchmod.plain(hay))
            items = [t for t in items if hit(t)]
        return items

    def transactions(self, q: dict, viewer: int = foldersmod.VIEWER) -> dict:
        d = self.data()
        items = d["txns"]
        if q.get("folder"):
            ids = set(d["folders"]["membership"][self._folder(d, q["folder"], viewer)["id"]])
            items = [t for t in items if t["transaction_id"] in ids]
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        items = self._filter(items, q, d["tax"], names)
        total = len(items)
        offset = max(0, _qint(q, "offset", 0))
        limit = min(500, max(1, _qint(q, "limit", 100)))
        page = items[offset:offset + limit]
        filtered = any(q.get(k) for k in FILTER_KEYS)
        months_on, days_on = {t["date"][:7] for t in page}, {t["date"][:10] for t in page}
        months, days = {}, {}
        for t in items:
            m, dd = t["date"][:7], t["date"][:10]
            if m in months_on:
                months.setdefault(m, {"count": 0, "spend_cents": 0})
                months[m]["count"] += 1
                months[m]["spend_cents"] += -t["amount_cents"] if engine.is_spend(t) else 0
            if dd in days_on:
                days[dd] = days.get(dd, 0) + (-t["amount_cents"] if engine.is_spend(t) else 0)
        if not filtered:
            for m, v in periodsmod.month_spend(d["txns"], d["tax"], d["as_of"], months).items():
                months[m]["spend_cents"] = v
        return {"items": [_txn_view(t, names, d["tax"]) for t in page], "total": total, "offset": offset,
                "next_offset": offset + limit if offset + limit < total else None,
                "sum_cents": sum(t["amount_cents"] for t in items),
                "spend_cents": sum(-t["amount_cents"] for t in items if engine.is_spend(t)),
                "filtered": filtered, "months": months, "days": days,
                "shown": periodsmod.shown_totals(items[:offset + limit], d["tax"])}

    def transaction(self, tid: str) -> dict:
        d = self.data()
        t = next((x for x in d["txns"] if x["transaction_id"] == tid), None)
        if not t:
            t = next((x for x in d["txns"] if x.get("split_of") == tid), None)
        if not t:
            raise ApiError(404, "no such transaction")
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        same = engine.counting([x for x in d["txns"] if x["merchant_key"] == t["merchant_key"]])
        v = _txn_view(t, names, d["tax"])
        v["merchant_stats"] = {"count": len(same), "total_cents": sum(x["amount_cents"] for x in same),
                               "first": min((x["date"] for x in same), default=None), "last": max((x["date"] for x in same), default=None)}
        v["raw_name"] = t.get("name")
        v["plaid_category"] = t.get("category_detailed") or t.get("category_primary")
        m = d["merchants"].get(t["merchant_key"])
        v["merchant_meta"] = {k: m.get(k) for k in ("what", "reason", "confidence", "source", "confirmed", "kind")} if m else None
        if t.get("split_of"):
            v["split"] = {"of": t["split_of"], "total_cents": d["bank_amounts"].get(t["split_of"]),
                          "parts": [{"id": x["transaction_id"], "part": x.get("split_part"), "category": x["category"], "path": d["tax"].path(x["category"]),
                                     "amount_cents": x["amount_cents"]} for x in d["txns"] if x.get("split_of") == t["split_of"]]}
        return v

    def patch_transaction(self, tid: str, body: dict) -> dict:
        d = self.data()
        if tid in d["splits"] or any(x["transaction_id"] == tid and x.get("split_of") for x in d["txns"]):
            raise ApiError(400, "edit the split instead")
        if not any(x["transaction_id"] == tid for x in d["txns"]):
            raise ApiError(404, "no such transaction")
        cat = body.get("category")
        if cat is not None and (cat not in d["tax"].nodes or not d["tax"].active(cat)):
            raise ApiError(400, "unknown category")
        cur = self.hub.execute("SELECT * FROM txn_overrides WHERE transaction_id=?", (tid,)).fetchone()
        row = dict(cur) if cur else {"category": None, "merchant_label": None, "note": None}
        for k in ("category", "merchant_label", "note"):
            if k in body:
                row[k] = _str(body, k) or None
        self.hub.execute(
            "INSERT INTO txn_overrides(transaction_id, category, merchant_label, note, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(transaction_id) DO UPDATE SET category=excluded.category, merchant_label=excluded.merchant_label, "
            "note=excluded.note, updated_at=excluded.updated_at",
            (tid, row["category"], row["merchant_label"], row["note"], hubdb.now()))
        self._bump()
        return self.transaction(tid)

    def patch_merchant(self, key: str, body: dict) -> dict:
        tax = hubdb.load_taxonomy(self.hub)
        cat = _str(body, "category")
        if cat is not None and (cat not in tax.nodes or not tax.active(cat)):
            raise ApiError(400, "unknown category")
        cur = self.hub.execute("SELECT * FROM merchants WHERE merchant_key=?", (key,)).fetchone()
        row = dict(cur) if cur else {"label": None, "category": None, "what": None, "kind": None}
        for k in ("label", "category", "what", "kind"):
            if k in body:
                row[k] = _str(body, k) or None
        decided = "category" in body or bool(body.get("confirm"))
        if body.get("confirm") and "category" not in body and not row.get("category"):
            shown = next((t["category"] for t in self.data()["txns"] if t["merchant_key"] == key), None)
            if shown is None:
                raise ApiError(404, "no such merchant")
            row["category"] = tax.normalise(shown)
        confirmed = 1 if decided else int(row.get("confirmed") or 0)
        source = "user" if decided else (row.get("source") or "user")
        self.hub.execute(
            "INSERT INTO merchants(merchant_key, label, category, updated_at, confirmed, source, what, kind, confidence, reason) VALUES(?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(merchant_key) DO UPDATE SET label=excluded.label, category=excluded.category, updated_at=excluded.updated_at, "
            "confirmed=excluded.confirmed, source=excluded.source, what=excluded.what, kind=excluded.kind",
            (key, row["label"], row["category"], hubdb.now(), confirmed, source, row.get("what"), row.get("kind"), row.get("confidence"), row.get("reason")))
        self._bump()
        return {"merchant_key": key, "label": row["label"], "category": row["category"], "confirmed": bool(confirmed), "source": source}

    def rules(self) -> list[dict]:
        return hubdb.rows(self.hub, "SELECT * FROM rules ORDER BY id")

    def add_rule(self, body: dict) -> dict:
        pat = (_str(body, "pattern") or "").strip()
        if len(pat) < 2:
            raise ApiError(400, "pattern too short")
        cat = _str(body, "category") or None
        tax = hubdb.load_taxonomy(self.hub)
        if cat and (cat not in tax.nodes or not tax.active(cat)):
            raise ApiError(400, "unknown category")
        field = _str(body, "field") or "any"
        if field not in ("any", "name", "merchant"):
            raise ApiError(400, "bad field")
        cur = self.hub.execute("INSERT INTO rules(pattern, field, category, label, created_at) VALUES(?,?,?,?,?)",
                               (pat, field, cat, _str(body, "label") or None, hubdb.now()))
        self._bump()
        return dict(self.hub.execute("SELECT * FROM rules WHERE id=?", (cur.lastrowid,)).fetchone())

    def delete_rule(self, rid: int) -> dict:
        n = self.hub.execute("DELETE FROM rules WHERE id=?", (rid,)).rowcount
        if not n:
            raise ApiError(404, "no such rule")
        self._bump()
        return {"deleted": rid}

    def taxonomy(self) -> dict:
        d = self.data()
        tax = d["tax"]
        counts = {}
        for t in d["txns"]:
            for a in tax.ancestors(t["category"]):
                counts[a] = counts.get(a, 0) + 1
        nodes = tax.as_list()
        for n in nodes:
            n["txn_count"] = counts.get(n["id"], 0)
        return {"nodes": nodes, "roles": [{"id": r, "label": ROLE_LABEL[r]} for r in ROLES]}

    def category_hints(self) -> dict:
        d = self.data()
        tax = d["tax"]
        since = (d["as_of"] - timedelta(days=90)).isoformat()
        used: dict[str, int] = {}
        names: dict[str, dict[str, int]] = {}
        for t in d["txns"]:
            c = t["category"]
            if not tax.active(c):
                continue
            if t["date"] >= since:
                used[c] = used.get(c, 0) + 1
            m = (t.get("merchant") or "").strip()
            if m:
                names.setdefault(c, {})[m] = names.setdefault(c, {}).get(m, 0) + 1
        top = [c for c, _ in sorted(used.items(), key=lambda kv: (-kv[1], kv[0]))][:8]
        merchants = {c: [m for m, _ in sorted(ms.items(), key=lambda kv: (-kv[1], kv[0]))][:8] for c, ms in names.items()}
        picks: list[tuple[str, str]] = []
        for r in hubdb.rows(self.hub, "SELECT created_at, payload FROM feedback WHERE undone_at IS NULL ORDER BY id DESC LIMIT 200"):
            p = _loads(r["payload"]) or {}
            for c in [p.get("category")] + [x.get("category") for x in p.get("parts") or [] if isinstance(x, dict)]:
                if isinstance(c, str):
                    picks.append((r["created_at"], c))
        for r in hubdb.rows(self.hub, "SELECT updated_at, category FROM merchants WHERE source='user' AND category IS NOT NULL ORDER BY updated_at DESC LIMIT 50"):
            picks.append((r["updated_at"], r["category"]))
        for r in hubdb.rows(self.hub, "SELECT updated_at, category FROM txn_overrides WHERE category IS NOT NULL ORDER BY updated_at DESC LIMIT 50"):
            picks.append((r["updated_at"], r["category"]))
        recent: list[str] = []
        for _, c in sorted(picks, key=lambda x: x[0] or "", reverse=True):
            if c not in recent and tax.active(c):
                recent.append(c)
            if len(recent) == 6:
                break
        plaid: dict[str, list[str]] = {}
        for code, node in PLAID_MAP:
            if node in tax.nodes:
                plaid.setdefault(node, []).append(code.replace("_", " ").lower())
        return {"recent": recent, "top": top, "merchants": merchants, "plaid": plaid}

    def add_node(self, body: dict) -> dict:
        tax = hubdb.load_taxonomy(self.hub)
        label = (_str(body, "label", 40) or "").strip()
        parent = _str(body, "parent_id")
        if len(label) < 2:
            raise ApiError(400, "label too short")
        if parent is not None and parent not in tax.nodes:
            raise ApiError(400, "unknown parent")
        if parent is not None and tax.depth(parent) >= 3:
            raise ApiError(400, "too deep")
        role = _str(body, "role")
        if parent is None and role not in ROLES:
            raise ApiError(400, "a bucket needs a role")
        nid = slug(label, parent)
        if nid in tax.nodes:
            raise ApiError(409, "already exists")
        stamp = hubdb.now()
        self.hub.execute("INSERT INTO taxonomy(id, parent_id, label, role, sort, source, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?)",
                         (nid, parent, label, role if parent is None else None, 500, "user", stamp, stamp))
        self._bump()
        return {"id": nid, "parent_id": parent, "label": label}

    def _merge_plans(self, moved: list[str], target: str) -> None:
        """The merged category plans what all of them planned, month by month. A month in which none has a plan has none."""
        months: dict[str, list[dict]] = {}
        for cat in [*moved, target]:
            for b in hubdb.rows(self.hub, "SELECT * FROM budget_versions WHERE category=?", (cat,)):
                months.setdefault(b["month_from"], []).append(b)
            if cat != target:
                self.hub.execute("DELETE FROM budgets WHERE category=?", (cat,))
        now: dict[str, dict] = {}
        for month in sorted(months):
            for b in months[month]:
                now.pop(b["category"], None)
                if not b["removed"]:
                    now[b["category"]] = b
            if not now:
                self.hub.execute("INSERT OR IGNORE INTO budget_stops(category, month_from) VALUES(?,?)", (target, month))
                continue
            rollover = now[target]["rollover"] if target in now else max(b["rollover"] for b in now.values())
            self.hub.execute("INSERT INTO budgets(category, month_from, amount_cents, rollover) VALUES(?,?,?,?) "
                             "ON CONFLICT(category, month_from) DO UPDATE SET amount_cents=excluded.amount_cents, rollover=excluded.rollover",
                             (target, month, sum(b["amount_cents"] for b in now.values()), rollover))

    def patch_node(self, nid: str, body: dict) -> dict:
        tax = hubdb.load_taxonomy(self.hub)
        if nid not in tax.nodes:
            raise ApiError(404, "no such category")
        n = dict(tax.nodes[nid])
        if "label" in body:
            label = (_str(body, "label", 40) or "").strip()
            if len(label) < 2:
                raise ApiError(400, "label too short")
            n["label"] = label
        if "parent_id" in body:
            parent = _str(body, "parent_id")
            if parent is not None:
                if parent not in tax.nodes or parent == nid or parent in tax.descendants(nid):
                    raise ApiError(400, "bad parent")
                if tax.depth(parent) + 1 + (max(tax.depth(x) for x in tax.descendants(nid)) - tax.depth(nid)) > 3:
                    raise ApiError(400, "too deep")
            elif not (n.get("role") or body.get("role")):
                raise ApiError(400, "a bucket needs a role")
            n["parent_id"] = parent
        if "role" in body:
            role = _str(body, "role")
            if role is not None and role not in ROLES:
                raise ApiError(400, "unknown role")
            n["role"] = role
        if n.get("parent_id") and ("parent_id" in body or "role" in body):
            n["role"] = None  # only a top-level group has a role of its own
        merged = None
        with self._tx():
            if body.get("merge_into"):
                target = _str(body, "merge_into")
                if target not in tax.nodes or target == nid or target in tax.descendants(nid):
                    raise ApiError(400, "bad merge target")
                merged = target
                n["archived"], n["merged_into"] = 1, target
                self._merge_plans(tax.descendants(nid), target)
                for old in tax.descendants(nid):
                    for table, col in (("merchants", "category"), ("txn_overrides", "category"), ("rules", "category"), ("bills", "category"), ("txn_splits", "category"),
                                       ("item_rules", "category"), ("receipt_items", "category"), ("receipt_links", "category")):
                        self.hub.execute(f"UPDATE {table} SET {col}=? WHERE {col}=?", (target, old))
                    if old != nid:
                        self.hub.execute("UPDATE taxonomy SET archived=1, merged_into=?, updated_at=? WHERE id=?", (target, hubdb.now(), old))
            if "archived" in body and not merged:
                n["archived"] = 1 if body["archived"] else 0
            self.hub.execute("UPDATE taxonomy SET label=?, parent_id=?, role=?, archived=?, merged_into=?, updated_at=? WHERE id=?",
                             (n["label"], n.get("parent_id"), n.get("role"), int(n.get("archived") or 0), n.get("merged_into"), hubdb.now(), nid))
        return {"id": nid, "label": n["label"], "parent_id": n.get("parent_id"), "role": n.get("role"), "archived": bool(n.get("archived")), "merged_into": n.get("merged_into")}

    def spend(self, q: dict) -> dict:
        d = self.data()
        ts, tax = d["ts"], d["tax"]
        months = ts["months"][-24:]
        show = _month(q.get("month"), ts["current"])
        if show not in ts["by_month"]:
            raise ApiError(404, "no data for that month")

        def node_row(nid: str) -> dict:
            n = dict(ts["nodes"][nid])
            n["month_cents"] = ts["by_month"][show].get(nid, 0)
            n["kids"] = [node_row(c) for c in tax.kids(nid) if any(ts["by_month"][m].get(c) for m in months)]
            return n
        buckets = [node_row(b) for b in tax.buckets() if tax.role(b) in OUTFLOW_ROLES]
        table = []
        for m in months:
            spend = sum(v for n, v in ts["by_month"][m].items() if tax.depth(n) == 0 and tax.role(n) in OUTFLOW_ROLES)
            table.append({"month": m, "spend_cents": spend, "income_cents": ts["income_by_month"][m], "pending_cents": ts["pending_by_month"][m],
                          "partial": m == ts["current"], "net_cents": ts["income_by_month"][m] - spend,
                          "buckets": {b: ts["by_month"][m].get(b, 0) for b in tax.buckets()}})
        return {"month": show, "months": months, "current": ts["current"], "last_full": ts["last_full"], "typical_from": ts["typical_from"],
                "totals": ts["totals"], "basis": ts["basis"], "table": table, "buckets": buckets,
                "reconcile": {"ok": d["reconcile"]["ok"], "checks": d["reconcile"]["checks"]}}

    def category_bars(self, q: dict, viewer: int = foldersmod.VIEWER) -> dict:
        period = q.get("period") or "month"
        if period not in catbars.PERIODS:
            raise ApiError(400, "period is week, month, quarter, year or all")
        d = self.data()
        args = (d["txns"], d["tax"], d["as_of"], d["ts"], d["recurring"], d["bills"]["bills"])
        out = catbars.figures(period, *args)
        live = [f for f in self._folders(d, viewer) if d["folders"]["members"].get(f["id"])]
        out["folders"] = catbars.folder_figures(period, d["folders"], live, *args)
        out["as_of_data"] = self._as_of(d)
        return out

    def periods(self, q: dict) -> dict:
        kind = q.get("kind") or "month"
        if kind not in periodsmod.KINDS:
            raise ApiError(400, "kind is week, month, quarter, year or all")
        at = None
        if q.get("at"):
            try:
                at = date.fromisoformat(q["at"])
            except ValueError:
                raise ApiError(400, "at is a date (YYYY-MM-DD)")
        d = self.data()
        try:
            out = periodsmod.figures(kind, d["txns"], d["tax"], d["as_of"], at=at)
        except ValueError:
            raise ApiError(404, "no such period in the bank data")
        out["as_of_data"] = self._as_of(d)
        return out

    def category_page(self, nid: str, q: dict) -> dict:
        d = self.data()
        tax, ts = d["tax"], d["ts"]
        if nid not in tax.nodes:
            raise ApiError(404, "no such category")
        allowed = set(tax.descendants(nid))
        items = [t for t in d["txns"] if t["category"] in allowed]
        months = ts["months"][-24:]
        n = ts["nodes"][nid]
        month = q.get("month")
        if month is not None:
            month = _month(month, ts["current"])
        shown_month = month or ts["current"]
        kids = [{**ts["nodes"][c], "month_cents": ts["by_month"].get(shown_month, {}).get(c, 0)} for c in tax.kids(nid)]
        kids = [k for k in kids if k["all_time_cents"] or k["month_cents"]]
        own_cents = ts["own_by_month"].get(shown_month, {}).get(nid, 0)
        merchants: dict[str, dict] = {}
        for t in engine.counting(items):
            m = merchants.setdefault(t["merchant_key"], {"merchant_key": t["merchant_key"], "merchant": t["merchant"], "count": 0, "cents": 0, "last": t["date"], "category": t["category"]})
            m["count"] += 1
            m["cents"] += -t["amount_cents"]
        top = sorted(merchants.values(), key=lambda m: -m["cents"])[:12]
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        shown = [t for t in items if not month or t["date"][:7] == month]
        rng = {"month": month} if month else {}
        if not month and q.get("period") in periodsmod.KINDS and q["period"] != "all":
            s0, e0 = periodsmod.bounds(q["period"], d["as_of"])
            rng = {"from": s0.isoformat(), "to": min(e0, d["as_of"]).isoformat(), "period": q["period"]}
        for k in ("from", "to"):
            if not month and q.get(k):
                try:
                    rng[k] = date.fromisoformat(q[k]).isoformat()
                except ValueError:
                    raise ApiError(400, f"{k} must be YYYY-MM-DD")
        if rng.get("from"):
            shown = [t for t in shown if t["date"][:10] >= rng["from"]]
        if rng.get("to"):
            shown = [t for t in shown if t["date"][:10] <= rng["to"]]
        accts_here = sorted({t["account_id"] for t in shown})
        if q.get("account"):
            shown = [t for t in shown if t["account_id"] == q["account"]]
        amount = q.get("amount") or "all"
        if amount not in ("all", "out", "in"):
            raise ApiError(400, "amount is all, out or in")
        if amount != "all":
            shown = [t for t in shown if (t["amount_cents"] < 0) == (amount == "out")]
        sort = q.get("sort") or "new"
        if sort not in CAT_SORTS:
            raise ApiError(400, "sort is " + ", ".join(CAT_SORTS))
        shown = sorted(shown, key=CAT_SORTS[sort])
        return {"node": n, "ancestors": [{"id": a, "label": tax.label(a)} for a in tax.ancestors(nid)],
                "monthly": [{"month": m, "cents": ts["by_month"][m].get(nid, 0), "count": ts.get("count_by_month", {}).get(m, {}).get(nid, 0) if ts.get("count_by_month") else None} for m in months],
                "kids": kids, "own_cents": own_cents, "shown_month": shown_month, "top_merchants": top, "stats": engine.detail_stats(items, d["as_of"]),
                "transactions": [_txn_view(t, names, tax) for t in shown[:300]], "transactions_total": len(shown), "month": month,
                "range": rng, "sort": sort, "amount": amount, "account": q.get("account") or None,
                "accounts": [{"account_id": a, "name": names.get(a) or ("Your entries" if a == entriesmod.ENTRY_ACCOUNT else a)} for a in accts_here],
                "foot": periodsmod.shown_totals(shown, tax),
                "basis": ts["basis"]}

    def merchant_page(self, key: str, q: dict) -> dict:
        d = self.data()
        tax = d["tax"]
        items = [t for t in d["txns"] if t["merchant_key"] == key]
        if not items:
            raise ApiError(404, "no such merchant")
        series = [r for r in d["recurring"] if r["merchant_key"] == key]
        s = series[0] if series else None
        bill = next((b for b in d["bills"]["bills"] if b.get("merchant_key") == key), None)
        m = d["merchants"].get(key) or {}
        months = engine.month_range(items, d["as_of"])[-24:]
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        whole = engine.merge_splits(items)
        stats = engine.detail_stats(whole, d["as_of"])
        due_day = (bill or {}).get("real_due_day") or (s or {}).get("due_day")
        cat = items[0]["category"]
        typical = d["ts"]["nodes"].get(cat, {}).get("typical_cents")
        return {
            "merchant_key": key, "merchant": items[0]["merchant"], "category": cat, "path": tax.path(cat), "role": tax.role(cat),
            "confirmed": items[0]["confirmed"], "source": items[0]["category_source"],
            "meta": {k: m.get(k) for k in ("what", "reason", "confidence", "kind", "label")},
            "series": s, "bill": bill, "raw_names": sorted({t.get("name") or "" for t in items})[:3],
            "monthly": engine.monthly_series(engine.counting(items), months),
            "charges": [{"date": t["date"], "amount_cents": t["amount_cents"], "pending": bool(t["pending"]), "id": t["transaction_id"]} for t in sorted(whole, key=lambda t: t["date"])],
            "on_time": engine.on_time(whole, due_day) if s and s["kind"] in ("bill", "subscription", "debt_payment") else [],
            "stats": stats, "typical_month_cents": typical,
            "transactions": [_txn_view(t, names, tax) for t in items[:300]], "transactions_total": len(items),
            "basis": {"typical": "median of the posted charges in the series" if s else None, "monthly": "sum of charges per month, refunds netted, pending included and marked"},
        }

    @staticmethod
    def _as_of(d: dict) -> str | None:
        return d["sync"].get("last_ok_at") or d["sync"].get("last_sync_at")

    def _folders(self, d: dict, viewer: int, archived: bool = False) -> list[dict]:
        return [f for f in d["folders"]["folders"] if foldersmod.visible(f, viewer) and (archived or not f.get("archived_at"))]

    def _folder(self, d: dict, slug: str, viewer: int) -> dict:
        hits = [f for f in self._folders(d, viewer, archived=True) if f["slug"] == slug]
        if not hits:
            raise ApiError(404, "no such folder")
        return min(hits, key=lambda f: (f["owner_id"] != viewer, f["id"]))

    def _folder_item(self, d: dict, f: dict) -> dict:
        fd, ts = d["folders"], d["ts"]
        fig = fd["figures"][f["id"]]
        members = fd["members"].get(f["id"], [])
        return {"id": f["id"], "slug": f["slug"], "name": f["name"], "color": f.get("color"), "sort": f["sort"], "visibility": f["visibility"],
                "owner_id": f["owner_id"], "archived": bool(f.get("archived_at")), "members_summary": foldersmod.members_summary(members),
                "month_spend_cents": fig["by_month"].get(ts["current"], 0),
                "typical_cents": foldersmod.typical(fig["by_month"], ts["typical_from"]) if fd["membership"][f["id"]] else None,
                "count": fig["count_by_month"].get(ts["current"], 0),
                "empty": "no-members" if not members else "no-matches" if not fd["membership"][f["id"]] else None}

    def folders_list(self, q: dict, viewer: int = foldersmod.VIEWER) -> dict:
        d = self.data()
        return {"folders": [self._folder_item(d, f) for f in self._folders(d, viewer, archived=q.get("archived") == "1")],
                "as_of": self._as_of(d), "month": d["ts"]["current"],
                "basis": "spend this month in each folder: posted and pending charges, refunds netted, transfers and income not counted; "
                         "folders can share a charge, so they are never added together"}

    def _merchant_labels(self, d: dict) -> dict[str, str]:
        out: dict[str, str] = {}
        for t in d["txns"]:
            out.setdefault(t["merchant_key"], t["merchant"])
        return out

    def _member_view(self, d: dict, m: dict, labels: dict[str, str]) -> tuple[str, str]:
        tax, ctx = d["tax"], d["folders"]["ctx"]
        k, ref = m["kind"], m["ref"]
        if k == "category":
            node = foldersmod.resolve_category(tax, ref)
            if not node:
                return tax.label(ref), "this category was retired: remove it or add the one that replaced it"
            detail = tax.path(node) + (" and its subcategories" if tax.kids(node) else "")
            return tax.label(node), detail + (f" (merged from {tax.label(ref)})" if node != ref else "")
        if k == "merchant":
            return labels.get(ref, ref), "every charge from this merchant"
        if k == "series":
            s = ctx["series"].get(ref)
            return (s["merchant"], f"{s['cadence']}, about {engine._fmt(s['typical_cents'])} a charge") if s else (ref.rsplit("|", 1)[0], "no longer detected as recurring")
        if k == "bill":
            b = next((b for b in d["bills"]["bills"] if str(b["id"]) == str(ref)), None)
            if not b:
                return f"Bill {ref}", "no longer on your list: brings nothing"
            return b["label"], (f"its charges from {b['merchant']}" if b.get("matched") else "not matched to a charge yet: brings nothing")
        if k == "rule":
            r = ctx["rules"].get(str(ref))
            return (f"Rule “{r['pattern']}”", "charges whose bank text contains it") if r else (f"Rule {ref}", "the rule was deleted: brings nothing")
        t = next((x for x in d["txns"] if ref in (x["transaction_id"], x.get("split_of"))), None)
        how = "left out" if m.get("mode") == "out" else "added by hand"
        return (t["merchant"], f"{t['date']} · {engine._fmt(abs(t['amount_cents'] if ref == t['transaction_id'] else foldersmod.whole_cents(t)))} · {how}") \
            if t else ("A charge", f"no longer in the bank data · {how}")

    def folder_page(self, slug: str, q: dict, viewer: int = foldersmod.VIEWER) -> dict:
        d = self.data()
        fd, ts, tax = d["folders"], d["ts"], d["tax"]
        f = self._folder(d, slug, viewer)
        month = _month(q.get("month"), ts["current"])
        if month not in ts["by_month"]:
            raise ApiError(404, "no data for that month")
        fid = f["id"]
        fig = fd["figures"][fid]
        members = fd["members"].get(fid, [])
        ids = fd["membership"][fid]
        rows = [fd["rows"][i] for i in ids]
        in_month = [t for t in rows if t["date"][:7] == month]
        counted = [t for t in in_month if engine.is_spend(t)]
        spend = fig["by_month"].get(month, 0)
        typical = foldersmod.typical(fig["by_month"], ts["typical_from"]) if ids else None
        merchants: dict[str, dict] = {}
        for t in counted:
            mm = merchants.setdefault(t["merchant_key"], {"merchant_key": t["merchant_key"], "label": t["merchant"], "eyebrow": tax.label(t["category"]),
                                                           "cents": 0, "count": 0})
            mm["cents"] += -t["amount_cents"]
            mm["count"] += 1
        top = sorted(merchants.values(), key=lambda x: (-x["cents"], x["label"]))[:8]
        others = set()
        for g in self._folders(d, viewer):
            if g["id"] != fid:
                others.update(fd["membership"][g["id"]])
        skipped = [t for t in in_month if not engine.is_spend(t)]
        kinds: dict[str, int] = {}
        for t in skipped:
            kinds[engine.role_of(t)] = kinds.get(engine.role_of(t), 0) + 1
        labels = self._merchant_labels(d)
        counts = fd["member_counts"].get(fid, {})
        mviews = []
        for i, m in enumerate(members):
            label, detail = self._member_view(d, m, labels)
            mviews.append({"kind": m["kind"], "ref": m["ref"], "mode": m["mode"], "label": label, "detail": detail, "matches": counts.get(i, 0)})
        nodes = set()
        for m in members:
            node = foldersmod.resolve_category(tax, m["ref"]) if m["kind"] == "category" else None
            if node:
                nodes |= foldersmod.category_nodes(tax, node)
        have = {m["ref"] for m in members if m["kind"] == "merchant"}
        sugg: dict[str, dict] = {}
        for t in d["txns"]:
            if t["category"] in nodes and t["merchant_key"] not in have and engine.is_spend(t):
                sg = sugg.setdefault(t["merchant_key"], {"kind": "merchant", "ref": t["merchant_key"], "label": t["merchant"], "count": 0, "cents": 0})
                sg["count"] += 1
                sg["cents"] += -t["amount_cents"]
        limit = min(200, max(1, _qint(q, "limit", 50)))
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        return {
            "folder": self._folder_item(d, f), "as_of": self._as_of(d), "month": month, "current": ts["current"],
            "spend_cents": spend, "typical_cents": typical, "delta_cents": spend - typical if typical is not None else None,
            "basis": f"Spend in {f['name']} for {month}: posted and pending charges, refunds netted, transfers and income listed but not "
                     f"counted, and a charge several members match counted once",
            "typical_basis": ts["basis"]["typical"],
            "months": [{"month": m, "cents": fig["by_month"].get(m, 0), "count": fig["count_by_month"].get(m, 0)} for m in ts["months"][-12:]],
            "top_merchants": top,
            "charges": [_txn_view(t, names, tax) for t in in_month[:limit]], "charges_total": len(in_month),
            "not_counted": {"count": len(skipped), "cents": sum(t["amount_cents"] for t in skipped), "kinds": kinds},
            "members": mviews,
            "suggestions": sorted(sugg.values(), key=lambda x: (-x["cents"], x["label"]))[:5],
            "in_other_folders": len({t["transaction_id"] for t in in_month} & others),
            "empty": "no-members" if not members else "no-matches" if not ids else None,
        }

    def spend_report(self, kind: str, ref: str | None, start: date, end: date, viewer: int = foldersmod.VIEWER) -> dict:
        d = self.data()
        tax, fd = d["tax"], d["folders"]
        if kind == "folder":
            f = self._folder(d, ref, viewer)
            scope_rows = [fd["rows"][i] for i in fd["membership"][f["id"]]]
            scope = {"kind": "folder", "slug": f["slug"], "name": f["name"]}
            what = f"folder {f['name']}"
        elif kind == "category":
            if ref not in tax.nodes:
                raise ApiError(404, "no such category")
            allowed = set(tax.descendants(ref))
            scope_rows = [t for t in d["txns"] if t["category"] in allowed]
            scope = {"kind": "category", "id": ref, "name": tax.label(ref), "path": tax.path(ref)}
            what = f"category {tax.path(ref)}"
        else:
            scope_rows = d["txns"]
            scope = {"kind": "all", "name": "Everything"}
            what = "everything"
        lo, hi = start.isoformat(), end.isoformat()
        rows = sorted((t for t in scope_rows if lo <= t["date"][:10] <= hi), key=lambda t: (t["date"], t["transaction_id"]))
        counted = [t for t in rows if engine.is_spend(t)]
        skipped = [t for t in rows if not engine.is_spend(t)]
        by_month: dict[str, dict] = {}
        m = lo[:7]
        while m <= hi[:7]:
            by_month[m] = {"month": m, "cents": 0, "count": 0}
            m = engine.next_month(m)
        merchants: dict[str, dict] = {}
        for t in counted:
            by_month[t["date"][:7]]["cents"] += -t["amount_cents"]
            by_month[t["date"][:7]]["count"] += 1
            mm = merchants.setdefault(t["merchant_key"], {"merchant_key": t["merchant_key"], "label": t["merchant"], "cents": 0, "count": 0})
            mm["cents"] += -t["amount_cents"]
            mm["count"] += 1
        kinds: dict[str, int] = {}
        for t in skipped:
            kinds[engine.role_of(t)] = kinds.get(engine.role_of(t), 0) + 1
        burn = 0
        for s in d["recurring"]:
            if not (s["active"] and s.get("counted", True) and s["kind"] in SERIES_KINDS):
                continue
            mk, inflow, typ = foldersmod.series_spec(s["series_key"], s)
            if not inflow and any(t["merchant_key"] == mk and foldersmod.whole_cents(t) < 0 and foldersmod.in_band(t, typ) for t in scope_rows):
                burn += s["yearly_cents"]
        return {"scope": scope, "from": lo, "to": hi, "spend_cents": sum(-t["amount_cents"] for t in counted), "count": len(counted),
                "by_month": list(by_month.values()), "by_merchant": sorted(merchants.values(), key=lambda x: (-x["cents"], x["label"]))[:10],
                "recurring_monthly_cents": burn // 12,
                "not_counted": {"count": len(skipped), "cents": sum(t["amount_cents"] for t in skipped), "kinds": kinds},
                "basis": f"spend in {what} from {lo} to {hi}: posted and pending charges, refunds netted, transfers and income not counted, "
                         f"each charge once; recurring is each active plan's yearly cost ÷ 12",
                "as_of": self._as_of(d), "today": d["as_of"].isoformat(), "reconcile_ok": d["reconcile"]["ok"],
                "transaction_ids": [t["transaction_id"] for t in counted]}

    def plan(self, month: str | None) -> dict:
        d = self.data()
        month = _month(month, d["as_of"].isoformat()[:7])
        budgets = hubdb.rows(self.hub, "SELECT * FROM budget_versions")
        p = engine.plan_month(d["txns"], budgets, month, d["tax"])
        p["has_plan"] = bool(p["rows"])
        p["suggested"] = engine.suggest_budgets(d["txns"], d["as_of"], d["tax"]) if not budgets else []
        p["day"] = d["as_of"].day if month == d["as_of"].isoformat()[:7] else None
        p["days"] = engine.days_in_month(month)
        p["goals"] = self.goals()
        return p

    def set_budget(self, body: dict) -> dict:
        tax = hubdb.load_taxonomy(self.hub)
        cat = _str(body, "category")
        if cat not in tax.nodes or tax.plan_role(cat) in ("excluded", "income"):
            raise ApiError(400, "not a spending category")
        month_from = _month(_str(body, "month_from"), _today().isoformat()[:7])
        planned = self.hub.execute("SELECT amount_cents, rollover, removed FROM budget_versions WHERE category=? AND month_from<=? "
                                   "ORDER BY month_from DESC LIMIT 1", (cat, month_from)).fetchone()
        if planned and not planned["removed"]:  # what is left out stays as it is in that month's plan
            body = {"amount_cents": planned["amount_cents"], "rollover": planned["rollover"], **body}
        amount = _int(body, "amount_cents", required=True)
        if amount < 0:
            raise ApiError(400, "amount must be >= 0")
        rollover = 1 if body.get("rollover", True) else 0
        self.hub.execute("INSERT INTO budgets(category, month_from, amount_cents, rollover) VALUES(?,?,?,?) "
                         "ON CONFLICT(category, month_from) DO UPDATE SET amount_cents=excluded.amount_cents, rollover=excluded.rollover",
                         (cat, month_from, amount, rollover))
        self._bump()
        return {"category": cat, "month_from": month_from, "amount_cents": amount, "rollover": bool(rollover)}

    def delete_budget(self, cat: str, month: str | None = None) -> dict:
        month = _month(month, _today().isoformat()[:7])
        try:
            date.fromisoformat(month + "-01")
        except ValueError:
            raise ApiError(400, "bad month")
        n = self.hub.execute(
            "INSERT INTO budget_stops(category, month_from) SELECT ?, ? WHERE "
            "(SELECT removed FROM budget_versions WHERE category=? AND month_from<=? ORDER BY month_from DESC LIMIT 1)=0",
            (cat, month, cat, month)).rowcount
        if n:
            self._bump()
        return {"deleted": n, "month_from": month}

    def adopt_suggestions(self) -> dict:
        d = self.data()
        month = d["as_of"].isoformat()[:7]
        n = 0
        with self._tx():
            for s in engine.suggest_budgets(d["txns"], d["as_of"], d["tax"]):
                self.set_budget({**s, "month_from": month})
                n += 1
        return {"created": n}

    def recurring(self) -> dict:
        d = self.data()
        rec = d["recurring"]
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        for r in rec:
            r["account"] = names.get(r["account_id"])
            r["path"] = d["tax"].path(r["category"])
        subs = [r for r in rec if engine.is_subscription(r) and r["active"] and r["counted"]]
        cancel = [r for r in subs if r["status"] == "cancel"]
        listed = d["bills"]["bills"]
        manual = [b for b in listed if not b["matched"]]
        keyed = self._keyed_views(d)
        ksubs = [k for k in keyed if k["kind"] == "subscription" and not k["ended"]]
        trial = self._trial_notes()
        today = d["as_of"].isoformat()
        total = billsmod.bills_total([r for r in rec if billsmod.bank_bill(r)], [b for b in listed if billsmod.added_bill(b, today)])
        return {
            "series": rec,
            "upcoming": self._recurring_upcoming(d, rec, keyed, manual, trial),
            "recent_charges": periodsmod.recent_charges(rec, d["txns"], d["as_of"]),
            "trial_banner": trialsmod.banner(self._trial_rows(), _today()),
            "trial_notes": {str(k): v for k, v in trial.items()},
            "bills": listed,
            "keyed": keyed,
            "suggested": self._suggested(d),
            "paydays": d["paydays"],
            "summary": {
                "subs_count": len(subs) + len(ksubs),
                "subs_monthly_cents": (sum(r["yearly_cents"] for r in subs) + sum(k["yearly_cents"] for k in ksubs)) // 12,
                "subs_yearly_cents": sum(r["yearly_cents"] for r in subs) + sum(k["yearly_cents"] for k in ksubs),
                "cancel_count": len(cancel),
                "cancel_yearly_cents": sum(r["yearly_cents"] for r in cancel),
                "bills_monthly_cents": sum(r["yearly_cents"] for r in rec if r["kind"] in ("bill", "debt_payment") and r["active"] and r["counted"]) // 12,
                "bills_yearly_cents": sum(r["yearly_cents"] for r in rec if r["kind"] in ("bill", "debt_payment") and r["active"] and r["counted"]),
                "listed": len(listed), "matched": sum(1 for b in listed if b["matched"]), "manual": len(manual),
                "manual_monthly_cents": sum(b.get("amount_cents") or 0 for b in manual),
                "unlisted": len(d["bills"]["unlisted_series"]),
                "unknown_bills_count": total["unknown_count"],
                "bills_total": total,
            },
        }

    @staticmethod
    def _recurring_upcoming(d: dict, rec: list[dict], keyed: list[dict], manual: list[dict], trial: dict) -> list[dict]:
        out = [{"series_key": r["series_key"], "merchant": r["merchant"], "merchant_key": r["merchant_key"], "date": r["next_expected"],
                "amount_cents": _next_cents(r), "kind": r["kind"], "late": r.get("late"), "variable": r["variable"],
                "trial": trial.get(r.get("keyed_bill_id")), **_proj_fields(r)} for r in _upcoming(rec)]
        out += [{"series_key": None, "bill_id": k["bill_id"], "merchant": k["merchant"], "merchant_key": None, "date": k["next_expected"],
                 "amount_cents": k["next_cents"] if k.get("next_cents") is not None else k["typical_cents"],
                 "kind": k["kind"], "late": k["late"], "variable": False, "keyed": True, "estimate": k["estimate"], "basis": k.get("basis"),
                 "trial": k["trial"], "key": f"bill:{k['bill_id']}", "orig_date": k.get("orig_date") or k["next_expected"], "rules": k.get("rules") or [],
                 "uncertain": ["estimate"] if k["estimate"] else [], "cadence": k.get("cadence")} for k in keyed if k["next_expected"] and not k["ended"] and k["kind"] != "income"]
        out += [{"series_key": None, "bill_id": b["id"], "merchant": b["label"], "merchant_key": None, "date": b["next_expected"] if b.get("projected")
                 else engine.next_due(int(b["due_day"]), d["as_of"]).isoformat(),
                 "amount_cents": _next_cents(b, "amount_cents"), "kind": b.get("kind") or "bill", "late": False, "variable": False, "estimate": True,
                 "basis": "from your list; not seen in the bank data yet", "trial": None, "key": f"bill:{b['id']}",
                 "orig_date": b.get("next_orig_date") or b.get("next_expected"), "rules": b.get("rules") or [],
                 "uncertain": ["estimate"], "cadence": "monthly"}
                for b in manual if not b.get("keyed") and b.get("due_day") and b.get("amount_cents") and b.get("active", 1)
                and (not b.get("projected") or b.get("next_expected"))]
        return sorted(out, key=lambda u: u["date"])

    def subscriptions(self) -> dict:
        d = self.data()
        tax, as_of = d["tax"], d["as_of"]
        names = {a["account_id"]: a.get("subtype") or a["type"] for a in d["accounts"]}
        listed = {b.get("series_key") for b in d["bills"]["bills"] if b.get("matched")}
        subs = [r for r in d["recurring"] if engine.is_subscription(r)]
        trial = self._trial_notes()

        def view(r: dict) -> dict:
            pc = r.get("price_change")
            return {"series_key": r["series_key"], "merchant": r["merchant"], "merchant_key": r["merchant_key"], "category": r["category"],
                    "path": tax.path(r["category"]), "cadence": r["cadence"], "typical_cents": r["typical_cents"],
                    "monthly_cents": r["yearly_cents"] // 12, "yearly_cents": r["yearly_cents"], "variable": r["variable"],
                    "first_seen": r["first_seen"], "last_charge": r["last_seen"], "next_expected": r["next_expected"], "late": r.get("late"),
                    "occurrences": r["occurrences"], "account": names.get(r["account_id"]), "on_your_list": r["series_key"] in listed,
                    "price_change": ({"from_cents": pc["from_cents"], "to_cents": pc["to_cents"], "pct": round(100 * (pc["to_cents"] / pc["from_cents"] - 1)) if pc["from_cents"] else None}
                                     if pc else None),
                    "status": r.get("status"), "cancelled_at": r.get("cancelled_at"), "charged_after_cancel": r.get("charged_after_cancel", False),
                    "keyed": bool(r.get("keyed_bill_id")), "tags": _tags(r.get("tags")), "ends_on": r.get("ends_on"), "trial": trial.get(r.get("keyed_bill_id")),
                    "flags": [], "actions": ["keep", "cancel", "cancelled"],
                    "basis": f"{r['occurrences']} charges, {r['cadence']}; typical is their median" + ("; one plan of several from this merchant" if r.get("band") else "")}
        active = [view(r) for r in subs if r["active"] and engine.counts_as_due(r)]
        cancelled = [view(r) for r in subs if r.get("status") == "cancelled" and not r.get("charged_after_cancel")]
        stopped = [view(r) for r in subs if not r["active"] and r.get("status") != "cancelled" and r["last_seen"] >= (as_of - timedelta(days=200)).isoformat()]
        for v in active:
            months = (as_of - date.fromisoformat(v["first_seen"])).days / 30.4
            if v["monthly_cents"] <= 3000 and months >= 6 and not v["on_your_list"] and not v["status"]:
                v["flags"].append("forgotten?")
            if v["charged_after_cancel"]:
                v["flags"].append("charged after you cancelled")
            if v["price_change"] and v["price_change"]["to_cents"] > v["price_change"]["from_cents"]:
                v["flags"].append("price went up")
        by_cat: dict[str, list[dict]] = {}
        for v in active:
            by_cat.setdefault(v["category"], []).append(v)
        dups = []
        for cat, vs in by_cat.items():
            if len(vs) >= 2 and tax.depth(cat) >= 2:
                for v in vs:
                    v["flags"].append("overlaps " + ", ".join(o["merchant"] for o in vs if o is not v))
                dups.append({"category": cat, "path": tax.path(cat), "series_keys": [v["series_key"] for v in vs],
                             "monthly_cents": sum(v["monthly_cents"] for v in vs)})
        active.sort(key=lambda v: -v["yearly_cents"])
        keyed = [k for k in self._keyed_views(d) if k["kind"] == "subscription"]
        yearly = sum(v["yearly_cents"] for v in active) + sum(k["yearly_cents"] for k in keyed if not k["ended"])
        return {"active": active, "keyed": keyed, "suggested_count": len(self._suggested(d)), "trial_banner": trialsmod.banner(self._trial_rows(), _today()), "cancelled": cancelled, "stopped": stopped, "duplicates": dups,
                "forgotten": [v["series_key"] for v in active if "forgotten?" in v["flags"]],
                "summary": {"count": len(active) + sum(1 for k in keyed if not k["ended"]), "monthly_cents": yearly // 12, "yearly_cents": yearly,
                            "cancelled_count": len(cancelled), "cancelled_yearly_cents": sum(v["yearly_cents"] for v in cancelled),
                            "stopped_count": len(stopped), "price_up_count": sum(1 for v in active if "price went up" in v["flags"])},
                "basis": "recurring charges found in the bank data with a steady cadence and amount, counted as subscriptions (a plan of "
                         "$100+ a cycle counts as a bill instead); a merchant with several plans shows each plan; monthly = yearly ÷ 12, the "
                         "same count and total as Bills › Subs; nothing here contacts anyone",
                "as_of": as_of.isoformat()}

    def entries_list(self) -> dict:
        d = self.data()
        tax = d["tax"]
        out = []
        for e in reversed(d["entries"]):
            out.append({"id": e["id"], "date": e["date"], "amount_cents": e["amount_cents"], "note": e["note"], "category": e["category"],
                        "category_label": tax.label(e["category"]) if e["category"] in tax.nodes else None, "suggested": e["cat_state"] != "user",
                        "source": e["source"], "state": e["state"], "matched": e["id"] in d["entry_match"],
                        "transaction_id": d["entry_match"].get(e["id"]) or f"{entriesmod.ENTRY_PREFIX}{e['id']}"})
        return {"entries": out, "summary": {"count": len(out), "matched": sum(1 for e in out if e["matched"]),
                                            "suggested": sum(1 for e in out if e["suggested"] and e["state"] != "dismissed")},
                "basis": "money you told the app about; one the bank also shows (same amount, within days) is matched to it and counted once"}

    def add_entry(self, body: dict, source: str = "app") -> dict:
        text = _str(body, "text", 300)
        if not text:
            raise ApiError(400, "text required")
        tax = hubdb.load_taxonomy(self.hub)
        merchants = {r["merchant_key"]: r for r in hubdb.rows(self.hub, "SELECT * FROM merchants")}
        try:
            row = entriesmod.add(self.hub, text, _today(), tax, merchants, source, None, hubdb.now())
        except entriesmod.NotAnEntry as e:
            raise ApiError(400, f"not an entry: {e}") from None
        self._bump()
        return {**row, "category_label": tax.label(row["category"])}

    def patch_entry(self, eid: int, body: dict) -> dict:
        row = self.hub.execute("SELECT * FROM entries WHERE id=?", (eid,)).fetchone()
        if not row:
            raise ApiError(404, "no such entry")
        e = dict(row)
        if "category" in body:
            cat = _str(body, "category")
            if not cat or cat not in hubdb.load_taxonomy(self.hub).nodes:
                raise ApiError(400, "unknown category")
            e["category"], e["cat_state"] = cat, "user"
        if body.get("confirm") is True:
            e["cat_state"] = "user"
        if "amount_cents" in body:
            a = _int(body, "amount_cents")
            if a is None or not 1 <= abs(a) <= entriesmod.MAX_CENTS:
                raise ApiError(400, "amount out of range")
            e["amount_cents"] = a
        if "date" in body:
            v = _str(body, "date")
            try:
                when = date.fromisoformat(v) if v and _ISO.fullmatch(v) else None
            except ValueError:
                when = None
            if when is None or when > _today() or (_today() - when).days > entriesmod.MAX_BACK_DAYS:
                raise ApiError(400, "bad date")
            e["date"] = v
        if "note" in body:
            e["note"] = (_str(body, "note", 80) or "").strip() or e["note"]
        if "state" in body:
            if body["state"] not in ("open", "dismissed"):
                raise ApiError(400, "bad state")
            e["state"] = body["state"]
        self.hub.execute("UPDATE entries SET date=?, amount_cents=?, note=?, category=?, cat_state=?, state=?, updated_at=? WHERE id=?",
                         (e["date"], e["amount_cents"], e["note"], e["category"], e["cat_state"], e["state"], hubdb.now(), eid))
        self._bump()
        return e

    def _keyed_views(self, d: dict) -> list[dict]:
        as_of = d["as_of"]
        out = []
        trial = self._trial_notes()
        for b in d["bills"]["bills"]:
            if not b.get("keyed") or b.get("matched"):
                continue
            cad = billsmod.cadence_of(b)
            amt = b.get("amount_cents") or 0
            nx = b.get("next_expected")
            proj = d.get("projection")
            if proj is not None:
                end62 = (as_of + timedelta(days=62)).isoformat()
                dates = [o["date"] for o in proj["occurrences"] if o["key"] == f"bill:{b['id']}" and o["date"] <= end62]
            else:
                dates = [x.isoformat() for x in billsmod.occurrences(b, date.fromisoformat(nx), as_of + timedelta(days=62), as_of)] if nx else []
            out.append({"bill_id": b["id"], "merchant": b["label"], "label": b["label"], "kind": b.get("kind") or "bill", "category": b.get("category"),
                        "path": d["tax"].path(b["category"]) if b.get("category") in d["tax"].nodes else None, "cadence": cad,
                        "typical_cents": amt, "yearly_cents": amt * {"weekly": 52, "biweekly": 26, "monthly": 12, "quarterly": 4, "yearly": 1}[cad],
                        "next_expected": nx, "late": bool(b.get("late")), "last_charge": b.get("last_charge"), "ends_on": b.get("ends_on"),
                        "ended": bool(b.get("ended")), "tags": _tags(b.get("tags")), "estimate": bool(b.get("estimate")), "paid_from": b.get("paid_from"),
                        "dates": dates, "keyed": True, "basis": b.get("basis"), "trial": trial.get(b["id"]),
                        "next_cents": b.get("next_cents"), "orig_date": b.get("next_orig_date"), "rules": b.get("rules") or []})
        return out

    def _counted_subs(self, d: dict) -> list[dict]:
        """The subscriptions Bills adds up, found in the bank or added by hand. A free trial counts once it ends."""
        running = {k for k, t in self._trial_notes().items() if t["trial_ends_on"] > d["as_of"].isoformat()}
        return [r for r in d["recurring"] if engine.is_subscription(r) and r["active"] and r["counted"] and r.get("keyed_bill_id") not in running] \
            + [k for k in self._keyed_views(d) if k["kind"] == "subscription" and not k["ended"] and k["bill_id"] not in running]

    def _trial_notes(self) -> dict:
        today = _today()
        return {r["id"]: {"note": v["note"], "trial_ends_on": v["trial_ends_on"], "trial_state": r["trial_state"], "phase": v["phase"]}
                for r in self._trial_rows() if r["state"] == "confirmed" and r["trial_state"] == "confirmed"
                for v in [trialsmod.view(r, today)] if v["trial_ends_on"]}

    def _suggested(self, d: dict | None = None) -> list[dict]:
        tax = d["tax"] if d else hubdb.load_taxonomy(self.hub)
        rows = hubdb.rows(self.hub, "SELECT * FROM bills WHERE state='suggested' AND active=1 ORDER BY amount_cents DESC, id")
        return [{"id": r["id"], "label": r["label"], "kind": r["kind"] or "subscription", "amount_cents": r["amount_cents"], "cadence": billsmod.cadence_of(r),
                 "next_date": r["next_date"], "ends_on": r["ends_on"], "tags": _tags(r["tags"]), "category": r["category"],
                 "path": tax.path(r["category"]) if r["category"] in tax.nodes else None, "basis": r["basis"], "price_source": r["price_source"],
                 "trial": bool(r["trial_state"]), "trial_ends_on": r["trial_ends_on"] if r["trial_state"] else None,
                 "trial_converted": bool(r["trial_state"] and r["trial_ends_on"] and r["trial_ends_on"] <= _today().isoformat())}
                for r in rows]

    def confirm_subs(self, body: dict) -> dict:
        items = body.get("items")
        if not isinstance(items, list) or not items or len(items) > 200:
            raise ApiError(400, "items required")
        plan, before = [], []
        for it in items:
            if not isinstance(it, dict):
                raise ApiError(400, "bad item")
            bid = _int(it, "id")
            row = self.hub.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone() if bid else None
            if not row or not (row["kind"] or row["next_date"] or row["cadence"]):
                raise ApiError(404, "no such subscription")
            if isinstance(it.get("after"), dict) and any(row[k] != it["after"][k] for k in CONFIRMS if k in it["after"]):
                raise ApiError(409, CHANGED)
            amt = _int(it, "amount_cents") if "amount_cents" in it else row["amount_cents"]
            if amt is not None and not 1 <= amt <= 10_000_000:
                raise ApiError(400, "amount out of range")
            tend = _str(it, "trial_ends_on") if "trial_ends_on" in it else row["trial_ends_on"]
            if tend and not (_ISO.fullmatch(tend) and _iso_ok(tend)):
                raise ApiError(400, "bad trial_ends_on")
            tst = row["trial_state"]
            if "state" in it:
                st = _str(it, "state")
                if st not in billsmod.KEYED_STATES:
                    raise ApiError(400, "bad state")
                if "trial_state" in it:
                    tst = _str(it, "trial_state")
                    if tst not in (None, "", *trialsmod.STATES):
                        raise ApiError(400, "bad trial_state")
                    tst = tst or None
            elif it.get("ok") is True:
                st = "confirmed"
                if not amt:
                    raise ApiError(400, "an amount is needed to confirm")
                if tst == "suggested":
                    tst = "confirmed"
            elif it.get("ok") is False:
                st = "declined"
            else:
                continue
            if tst and not tend:
                raise ApiError(400, "a free trial needs the day it ends")
            if (st, amt, tst, tend) == (row["state"], row["amount_cents"], row["trial_state"], row["trial_ends_on"]):
                continue
            nxt = tend if tst and tend != row["trial_ends_on"] and row["next_date"] == row["trial_ends_on"] else row["next_date"]
            plan.append((bid, st, amt, tst, tend, nxt))
            before.append({"id": bid, **{k: row[k] for k in CONFIRMS}, "after": dict(zip(CONFIRMS, (st, amt, tst, tend)))})
        stamp = hubdb.now()
        with self._tx():
            for bid, st, amt, tst, tend, nxt in plan:
                self.hub.execute("UPDATE bills SET state=?, amount_cents=?, trial_state=?, trial_ends_on=?, next_date=?, confirmed_at=?, updated_at=? WHERE id=?",
                                 (st, amt, tst, tend, nxt, stamp if st == "confirmed" else None, stamp, bid))
        return {"confirmed": sum(1 for p in plan if p[1] == "confirmed"), "declined": sum(1 for p in plan if p[1] == "declined"),
                "trials": sum(1 for p in plan if p[1] == "confirmed" and p[3] == "confirmed"), "changed": len(plan), "before": before}

    def _trial_rows(self) -> list[dict]:
        return hubdb.rows(self.hub, "SELECT * FROM bills WHERE trial_state IS NOT NULL AND active=1 ORDER BY trial_ends_on, id")

    def trials(self) -> dict:
        today = _today()
        rows = self._trial_rows()
        known = [r for r in rows if r["state"] == "confirmed" and r["trial_state"] != "suggested"]
        return {"banner": trialsmod.banner(rows, today), "trials": [trialsmod.view(r, today) for r in known],
                "suggested_count": sum(1 for r in rows if r["state"] == "suggested" and r["trial_state"] == "suggested"),
                "undo": [r["id"] for r in rows if r["trial_undo"]], "today": today.isoformat(),
                "basis": "only trials you confirmed; the banner shows from 7 days before one converts until you answer"}

    def trial_action(self, bid: int, body: dict) -> dict:
        action = _str(body, "action")
        if action not in ("cancelled", "keep"):
            raise ApiError(400, "action: cancelled or keep")
        row = self.hub.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone()
        if not row or not row["trial_state"]:
            raise ApiError(404, "no such trial")
        if row["state"] != "confirmed" or row["trial_state"] != "confirmed":
            raise ApiError(409, "only a confirmed trial has these buttons")
        if action == "cancelled":
            ts, ends = "cancelled", trialsmod.cancel_end(dict(row), _today())
        else:
            ts, ends = "converted", row["ends_on"]
        snap = {"trial_state": row["trial_state"], "ends_on": row["ends_on"], "after": {"ends_on": ends}}
        self.hub.execute("UPDATE bills SET trial_state=?, ends_on=?, trial_undo=?, updated_at=? WHERE id=?",
                         (ts, ends, json.dumps(snap), hubdb.now(), bid))
        self._bump()
        return {"id": bid, "trial_state": ts, "ends_on": ends, "undo": True,
                "summary": (f"Cancelled: {row['label']} stops after {ends}" if ts == "cancelled" else f"Kept: {row['label']} is a normal subscription now")}

    def trial_undo(self, bid: int) -> dict:
        row = self.hub.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone()
        if not row or not row["trial_state"]:
            raise ApiError(404, "no such trial")
        snap = _loads(row["trial_undo"])
        if not isinstance(snap, dict) or row["trial_state"] not in ("cancelled", "converted"):
            raise ApiError(409, "nothing to undo")
        if "after" in snap and snap["after"]["ends_on"] != row["ends_on"]:
            raise ApiError(409, CHANGED)
        self.hub.execute("UPDATE bills SET trial_state=?, ends_on=?, trial_undo=NULL, updated_at=? WHERE id=?",
                         (snap.get("trial_state"), snap.get("ends_on"), hubdb.now(), bid))
        self._bump()
        return {"id": bid, "trial_state": snap.get("trial_state"), "ends_on": snap.get("ends_on"), "undone": True}

    def mark_recurring(self, key: str, body: dict) -> dict:
        status = _str(body, "status")
        if status not in ("keep", "cancel", "cancelled", "dismiss", "notbill", None, ""):
            raise ApiError(400, "bad status")
        note = _str(body, "note")
        if not status:
            self.hub.execute("UPDATE recurring_marks SET status='', note=?, updated_at=? WHERE series_key=? AND kind IS NOT NULL", (note or None, hubdb.now(), key))
            self.hub.execute("DELETE FROM recurring_marks WHERE series_key=? AND kind IS NULL", (key,))
        else:
            cancelled_on = _today().isoformat() if status == "cancelled" else None
            self.hub.execute("INSERT INTO recurring_marks(series_key, status, note, updated_at, cancelled_on) VALUES(?,?,?,?,?) "
                             "ON CONFLICT(series_key) DO UPDATE SET status=excluded.status, note=excluded.note, updated_at=excluded.updated_at, "
                             "cancelled_on=CASE WHEN excluded.status='cancelled' THEN COALESCE(recurring_marks.cancelled_on, excluded.cancelled_on) ELSE NULL END",
                             (key, status, note or None, hubdb.now(), cancelled_on))
        self._bump()
        return {"series_key": key, "status": status or None}

    def planner_view(self) -> dict:
        d = self.data()
        out = dict(d["planner"])
        out["sync"] = d["sync"]
        found = self._pay_suggestions(d, answered=True) if out["needs_pay"] else []
        out["pay_suggestion"] = found[0] if found else None
        return out

    def _pay_suggestions(self, d: dict, answered: bool) -> list[dict]:
        skip = {p["key"] for p in d["pay"]["series"]}
        if answered:
            skip |= {r["series_key"] for r in hubdb.rows(self.hub, "SELECT series_key FROM pay_series WHERE source='detected' AND series_key IS NOT NULL")}
        return paysuggest.suggest(d["txns"], d["as_of"], skip)

    def _known_keys(self, d: dict) -> set[str]:
        return ({r["series_key"] for r in d["recurring"]} | {f"bill:{b['id']}" for b in d["bills"]["bills"] if b.get("id") is not None}
                | {p["key"] for p in d["pay"]["series"]})

    def _rule_view(self, rid: int) -> dict:
        row = self.hub.execute("SELECT * FROM series_rules WHERE id=?", (rid,)).fetchone()
        if row is None:
            raise ApiError(404, "no such rule")
        return dict(row)

    def _after(self, key: str) -> dict | None:
        s = self.data()["projection"]["series"].get(key)
        nxt = s["next"] if s else None
        return {"date": nxt["date"], "orig_date": nxt["orig_date"], "amount_cents": nxt["amount_cents"], "column": nxt.get("column")} if nxt else None

    def add_series_rule(self, body: dict) -> dict:
        d = self.data()
        key = _str(body, "series_key", 200)
        if not key or key not in self._known_keys(d):
            raise ApiError(404, "no such bill or paycheck")
        field, scope = _str(body, "field"), _str(body, "scope") or "one"
        if field not in plannermod.FIELDS:
            raise ApiError(400, "field must be one of " + ", ".join(plannermod.FIELDS))
        if scope not in plannermod.SCOPES:
            raise ApiError(400, "scope must be one or forward")
        frm = _date(body, "from_date")
        if not frm:
            raise ApiError(400, "from_date required")
        until = _date(body, "until_date")
        if until and (scope != "forward" or until < frm):
            raise ApiError(400, "until_date only on a forward rule, on or after from_date")
        is_pay = any(p["key"] == key for p in d["pay"]["series"])
        if scope == "one" and not any(o["key"] == key and o["orig_date"] == frm for o in d["projection"]["occurrences"]):
            raise ApiError(400, "no projected date for this bill on from_date")
        raw = body.get("value")
        if field == "amount":
            v = _int(body, "value", required=True)
            if not 0 <= v <= 10**9:
                raise ApiError(400, "value: cents 0..1,000,000,000")
            value = str(v)
        elif field == "cadence":
            value = _str(body, "value", 800) or ""
            parsed = engine.parse_cadence(value)
            if scope != "forward" or parsed is None or (not is_pay and parsed[0] not in plannermod.BILL_CADENCES) \
                    or (is_pay and parsed[0] not in plannermod.PAY_CADENCES):
                raise ApiError(400, "cadence: a forward rule with a known cadence")
            if is_pay:
                days = sorted({o[f] for o in d["projection"]["occurrences"] if o["key"] == key for f in ("date", "orig_date")})
                if frm not in days:
                    near = [x for x in days if x <= frm]
                    raise ApiError(400, "from_date: a payday of this paycheck" + (f" (the one on or before it: {near[-1]})" if near else ""))
                rolled = next((o["date"] for o in d["projection"]["occurrences"] if o["key"] == key and o["orig_date"] == frm), None)
                if parsed[0] in ("weekly", "biweekly") and rolled and rolled < frm:
                    frm = rolled
        elif field == "day":
            value = _date(body, "value")
            if not value:
                raise ApiError(400, "value: the new date, YYYY-MM-DD")
            if scope == "forward":
                self._check_forward_day(d, key, frm, value)
        elif field == "paycheck":
            if is_pay:
                raise ApiError(400, "a paycheck has no paycheck")
            value = _str(body, "value", 12) or ""
            if scope == "one":
                if value != "paid":
                    value = _date(body, "value") or ""
                    if not any(c["payday"] == value for c in d["planner"]["columns"]) and value != (d["planner"]["current"].get("from") or ""):
                        raise ApiError(400, "value: a payday shown in the planner, or paid")
            elif not (value.lstrip("+-").isdigit() and -6 <= int(value) <= 6 and int(value) != 0):
                raise ApiError(400, "value: paychecks earlier (-1) or later (+1), from now on")
        elif field == "category":
            value = _str(body, "value", 80) or ""
            if value not in d["tax"].nodes or not d["tax"].active(value):
                raise ApiError(400, "value: a live category")
        else:
            if raw not in (None, "1", 1, True):
                raise ApiError(400, "skip takes no value")
            value = "1"
        cur = self.hub.execute("INSERT INTO series_rules(series_key, field, value, scope, from_date, until_date, created_at) VALUES(?,?,?,?,?,?,?)",
                               (key, field, value, scope, frm, until, hubdb.now()))
        self._bump()
        return {"rule": self._rule_view(cur.lastrowid), "next": self._after(key), "undo": f"/api/series-rules/{cur.lastrowid}/undo"}

    def _check_forward_day(self, d: dict, key: str, frm: str, value: str) -> None:
        occ = [o for o in d["projection"]["occurrences"] if o["key"] == key]
        me = next((o for o in occ if o["orig_date"] == frm), None)
        if me is None:
            raise ApiError(400, "no projected date for this bill on from_date")
        before = [max(o["date"], o["orig_date"]) for o in occ if o["orig_date"] < frm]
        after = [min(o["date"], o["orig_date"]) for o in occ if o["orig_date"] > frm]
        lo = min(d["as_of"].isoformat(), frm)
        if value < lo or (before and value <= max(before)):
            raise ApiError(400, f"value: from now on, a date after {max(before)} (This one moves just this one)" if before and value >= lo
                           else f"value: from now on, a date on or after {lo}")
        if after and value >= min(after):
            raise ApiError(400, f"value: from now on, a date before the next one ({min(after)}); This one moves just this one, Repeats changes how often")
        cad = engine.parse_cadence(me.get("cadence_value") or "")
        if cad and cad[0] == "semimonthly":
            slot = engine._slot(cad[1], engine._parse(frm))
            if engine._parse(value).day in cad[1] and engine._parse(value).day != slot:
                raise ApiError(400, "value: that day of the month is already the other payday; This one moves just this one")

    def undo_series_rule(self, rid: int) -> dict:
        rule = self._rule_view(rid)
        if not rule["undone_at"]:
            self.hub.execute("UPDATE series_rules SET undone_at=? WHERE id=? AND undone_at IS NULL", (hubdb.now(), rid))
            self._bump()
        return {"rule": self._rule_view(rid), "next": self._after(rule["series_key"]), "redo": f"/api/series-rules/{rid}/redo"}

    def redo_series_rule(self, rid: int) -> dict:
        rule = self._rule_view(rid)
        if rule["undone_at"]:
            self.hub.execute("UPDATE series_rules SET undone_at=NULL WHERE id=?", (rid,))
            self._bump()
        return {"rule": self._rule_view(rid), "next": self._after(rule["series_key"]), "undo": f"/api/series-rules/{rid}/undo"}

    def _pay_fields(self, body: dict, partial: bool) -> dict:
        out: dict = {}
        if "label" in body or not partial:
            out["label"] = ((_str(body, "label", 60) or "").strip() or "Paycheck")
        if "cadence" in body or not partial:
            cad = _str(body, "cadence")
            if cad not in plannermod.PAY_CADENCES:
                raise ApiError(400, "cadence: " + ", ".join(plannermod.PAY_CADENCES))
            out["cadence"] = cad
            days = body.get("days")
            if cad == "semimonthly":
                vals = days if isinstance(days, list) else str(days or "").split(",")
                try:
                    ds = sorted({int(x) for x in vals if str(x).strip()})
                except (TypeError, ValueError):
                    raise ApiError(400, "days: two days of the month")
                if len(ds) != 2 or not all(1 <= x <= 31 for x in ds):
                    raise ApiError(400, "days: two days of the month (31 = the last day)")
                out["days"] = f"{ds[0]},{ds[1]}"
            elif cad == "dates":
                vals = days if isinstance(days, list) else str(days or "").split(",")
                try:
                    ds = sorted({date.fromisoformat(str(x).strip()).isoformat() for x in vals if str(x).strip()})
                except ValueError:
                    raise ApiError(400, "days: dates YYYY-MM-DD")
                if not 1 <= len(ds) <= 60:
                    raise ApiError(400, "days: 1 to 60 dates")
                out["days"] = ",".join(ds)
            else:
                out["days"] = None
        if "anchor_date" in body or not partial:
            out["anchor_date"] = _date(body, "anchor_date")
            if not out["anchor_date"] and out.get("cadence", "biweekly") in ("weekly", "biweekly", "monthly"):
                raise ApiError(400, "anchor_date: one payday, YYYY-MM-DD")
        if "amount_cents" in body or not partial:
            amt = _int(body, "amount_cents", required=not partial)
            if amt is not None and not 0 < amt <= 10**9:
                raise ApiError(400, "amount_cents: more than 0")
            out["amount_cents"] = amt
        if "active" in body:
            out["active"] = 1 if body.get("active") else 0
        return out

    def add_pay_series(self, body: dict) -> dict:
        d = self.data()
        key = _str(body, "series_key", 200)
        stamp = hubdb.now()
        match = _str(body, "match_key", 200)
        if match and "picks" in body:
            row = self._save_picks(d, match, body, stamp)
        elif match:
            sug = next((p for p in self._pay_suggestions(d, answered=False) if p["merchant_key"] == match), None)
            if sug is None:
                raise ApiError(404, "no such paycheck to confirm")
            on = 1 if body.get("active", True) else 0
            if on:
                self.patch_merchant(sug["series_key"], {"category": paysuggest.INCOME_CATEGORY})
            self.hub.execute("INSERT INTO pay_series(label, cadence, amount_cents, source, active, series_key, created_at, updated_at) "
                             "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_key) WHERE series_key IS NOT NULL DO UPDATE SET active=excluded.active, "
                             "updated_at=excluded.updated_at", (sug["label"], sug["cadence"].split(":")[0], sug["amount_cents"], "detected", on,
                                                                 sug["series_key"], stamp, stamp))
            row = self.hub.execute("SELECT * FROM pay_series WHERE series_key=?", (sug["series_key"],)).fetchone()
        elif key:
            det = next((p for p in d["pay"]["series"] if p["key"] == key and p["source"] == "detected"), None)
            if det is None:
                raise ApiError(404, "no such deposit series")
            on = 1 if body.get("active", True) else 0
            self.hub.execute("INSERT INTO pay_series(label, cadence, amount_cents, source, active, series_key, created_at, updated_at) "
                             "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_key) WHERE series_key IS NOT NULL DO UPDATE SET active=excluded.active, "
                             "updated_at=excluded.updated_at", (det["label"], det["cadence"].split(":")[0], det["amount_cents"], "detected", on, key, stamp, stamp))
            row = self.hub.execute("SELECT * FROM pay_series WHERE series_key=?", (key,)).fetchone()
        else:
            f = self._pay_fields(body, partial=False)
            cur = self.hub.execute("INSERT INTO pay_series(label, cadence, anchor_date, amount_cents, source, active, days, created_at, updated_at) "
                                   "VALUES(?,?,?,?,'hand',1,?,?,?)", (f["label"], f["cadence"], f["anchor_date"], f["amount_cents"], f["days"], stamp, stamp))
            row = self.hub.execute("SELECT * FROM pay_series WHERE id=?", (cur.lastrowid,)).fetchone()
        self._bump()
        return {"pay_series": dict(row), "needs_pay": self.data()["planner"]["needs_pay"]}

    def pay_picks(self, query: dict) -> dict:
        d = self.data()
        ids = [x for x in (query.get("ids") or "").split(",") if x][:200]
        return paysuggest.picks(d["txns"], d["as_of"], ids, query.get("cadence") or None)

    def _save_picks(self, d: dict, match: str, body: dict, stamp: str):
        """The paycheck from the deposits the user ticked. Like Yes on a suggestion, every deposit from that payer, past and
        future, counts as pay; when the planner sees no rhythm in them, the one from the picks is kept as a paycheck by hand."""
        ids = body.get("picks")
        if not isinstance(ids, list) or not 0 < len(ids) <= 200 or not all(isinstance(x, str) for x in ids):
            raise ApiError(400, "picks: the ids of the deposits that are pay")
        pick = paysuggest.picks(d["txns"], d["as_of"], ids, _str(body, "cadence", 20))["pick"]
        if pick is None or pick["payers"] != 1:
            raise ApiError(400, "picks: deposits from one payer")
        o = pick["offer"]
        if o is None:
            raise ApiError(400, f"cadence: {', '.join(paysuggest.PICK_CADENCES)}")
        if o["merchant_key"] != match:
            raise ApiError(400, "match_key: the payer of the picks")
        self.patch_merchant(o["series_key"], {"category": paysuggest.INCOME_CATEGORY})
        cad = o["cadence"].split(":")[0]
        self.hub.execute("INSERT INTO pay_series(label, cadence, amount_cents, source, active, series_key, created_at, updated_at) "
                         "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(series_key) WHERE series_key IS NOT NULL DO UPDATE SET active=excluded.active, "
                         "updated_at=excluded.updated_at", (o["label"], cad, o["amount_cents"], "detected", 1, o["series_key"], stamp, stamp))
        self._bump()
        if any(p["key"] == o["series_key"] and p["active"] for p in self.data()["pay"]["series"]):
            return self.hub.execute("SELECT * FROM pay_series WHERE series_key=?", (o["series_key"],)).fetchone()
        self.hub.execute("UPDATE pay_series SET active=0 WHERE series_key=?", (o["series_key"],))
        days = o["cadence"].split(":")[1] if cad == "semimonthly" else None
        cur = self.hub.execute("INSERT INTO pay_series(label, cadence, anchor_date, amount_cents, source, active, days, created_at, updated_at) "
                               "VALUES(?,?,?,?,'hand',1,?,?,?)", (o["label"], cad, None if days else o["last"], o["amount_cents"], days, stamp, stamp))
        return self.hub.execute("SELECT * FROM pay_series WHERE id=?", (cur.lastrowid,)).fetchone()

    def patch_pay_series(self, pid: int, body: dict) -> dict:
        row = self.hub.execute("SELECT * FROM pay_series WHERE id=?", (pid,)).fetchone()
        if row is None:
            raise ApiError(404, "no such paycheck")
        f = self._pay_fields(body, partial=True)
        if row["source"] != "hand" and set(f) - {"active"}:
            raise ApiError(400, "a detected paycheck takes only active; its dates and amount come from the deposits (or a rule)")
        if f.get("cadence") and "anchor_date" not in f and f["cadence"] in ("weekly", "biweekly", "monthly") and not row["anchor_date"]:
            raise ApiError(400, "anchor_date: one payday, YYYY-MM-DD")
        if f:
            sets = ", ".join(f"{k}=?" for k in f)
            self.hub.execute(f"UPDATE pay_series SET {sets}, updated_at=? WHERE id=?", (*f.values(), hubdb.now(), pid))
            self._bump()
        return {"pay_series": dict(self.hub.execute("SELECT * FROM pay_series WHERE id=?", (pid,)).fetchone()),
                "needs_pay": self.data()["planner"]["needs_pay"]}

    def set_planner_carry(self, body: dict) -> dict:
        on = body.get("on")
        if not isinstance(on, bool):
            raise ApiError(400, "on must be true or false")
        hubdb.set_setting(self.hub, plannermod.CARRY_SETTING, "1" if on else "0")
        self._bump()
        return {"carry": on}

    def add_bill(self, body: dict) -> dict:
        label = (_str(body, "label", 60) or "").strip()
        if not label:
            raise ApiError(400, "label required")
        day = _int(body, "due_day")
        if day is not None and not 1 <= day <= 31:
            raise ApiError(400, "due_day 1..31")
        amount = _int(body, "amount_cents")
        paid_from = _str(body, "paid_from")
        if paid_from not in (None, "", "checking", "card", "elsewhere"):
            raise ApiError(400, "bad paid_from")
        tax = hubdb.load_taxonomy(self.hub)
        cat = _str(body, "category")
        if cat and cat not in tax.nodes:
            raise ApiError(400, "unknown category")
        k = _keyed_fields(body, {})
        if k.get("next_date") and day is None:
            day = int(k["next_date"][8:10])
        cur = self.hub.execute("INSERT INTO bills(label, due_day, amount_cents, variable, series_key, category, paid_from, source, note, created_at, updated_at, "
                               "kind, cadence, next_date, ends_on, tags, trial_state, trial_ends_on) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (label, day, amount, 1 if body.get("variable") else 0, _str(body, "series_key") or None, cat or None, paid_from or None,
                                _str(body, "source") or "manual", _str(body, "note") or None, hubdb.now(), hubdb.now(),
                                k.get("kind"), k.get("cadence"), k.get("next_date"), k.get("ends_on"), k.get("tags"), k.get("trial_state"), k.get("trial_ends_on")))
        self._bump()
        return dict(self.hub.execute("SELECT * FROM bills WHERE id=?", (cur.lastrowid,)).fetchone())

    def patch_bill(self, bid: int, body: dict) -> dict:
        cur = self.hub.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone()
        if not cur:
            raise ApiError(404, "no such bill")
        row = dict(cur)
        if "label" in body:
            row["label"] = (_str(body, "label", 60) or row["label"]).strip()
        if "due_day" in body:
            d = _int(body, "due_day")
            if d is not None and not 1 <= d <= 31:
                raise ApiError(400, "due_day 1..31")
            row["due_day"] = d
        if "amount_cents" in body:
            row["amount_cents"] = _int(body, "amount_cents")
        if "paid_from" in body:
            pf = _str(body, "paid_from")
            if pf not in (None, "", "checking", "card", "elsewhere"):
                raise ApiError(400, "bad paid_from")
            row["paid_from"] = pf or None
        if "series_key" in body:
            row["series_key"] = _str(body, "series_key") or None
        if "note" in body:
            row["note"] = _str(body, "note") or None
        if "active" in body:
            row["active"] = 1 if body["active"] else 0
        if "variable" in body:
            row["variable"] = 1 if body["variable"] else 0
        if "category" in body:
            cat = _str(body, "category")
            if cat and cat not in hubdb.load_taxonomy(self.hub).nodes:
                raise ApiError(400, "unknown category")
            row["category"] = cat or None
        row.update(_keyed_fields(body, row))
        if "next_date" in body and row.get("next_date") and "due_day" not in body:
            row["due_day"] = int(row["next_date"][8:10])
        if "state" in body:
            st = _str(body, "state")
            if st not in billsmod.KEYED_STATES:
                raise ApiError(400, "bad state")
            row["state"] = st
        self.hub.execute("UPDATE bills SET label=?, due_day=?, amount_cents=?, variable=?, series_key=?, paid_from=?, note=?, active=?, category=?, kind=?, "
                         "cadence=?, next_date=?, ends_on=?, tags=?, state=?, trial_state=?, trial_ends_on=?, updated_at=? WHERE id=?",
                         (row["label"], row["due_day"], row["amount_cents"], row["variable"], row["series_key"], row["paid_from"], row["note"], row["active"],
                          row["category"], row["kind"], row["cadence"], row["next_date"], row["ends_on"], row["tags"], row["state"], row["trial_state"],
                          row["trial_ends_on"], hubdb.now(), bid))
        self._bump()
        return row

    def _forget_bill(self, bid: int) -> None:
        """What was saved about a bill that is gone: its planner changes and answers. Folder links stay for the Undo of the folder."""
        self.hub.execute("UPDATE series_rules SET undone_at=? WHERE series_key=? AND undone_at IS NULL", (hubdb.now(), f"bill:{bid}"))
        self.hub.execute("DELETE FROM check_marks WHERE key=?", (f"bill:{bid}",))

    def delete_bill(self, bid: int) -> dict:
        with self._tx():
            if not self.hub.execute("DELETE FROM bills WHERE id=?", (bid,)).rowcount:
                raise ApiError(404, "no such bill")
            self._forget_bill(bid)
        return {"deleted": bid}

    def checks(self) -> dict:
        d = self.data()
        tax = d["tax"]
        marks = {r["key"]: r["action"] for r in hubdb.rows(self.hub, "SELECT * FROM check_marks")}
        items = []
        by_key: dict[str, dict] = {}
        for t in d["txns"]:
            if t.get("confirmed") or not engine.is_spend(t):
                continue
            m = by_key.setdefault(t["merchant_key"], {"merchant_key": t["merchant_key"], "merchant": t["merchant"], "count": 0, "cents": 0, "abs": 0, "category": t["category"], "last": t["date"],
                                                      "source": t["category_source"], "plaid": tax.normalise(tax.leaf_for_plaid(t.get("category_primary"), t.get("category_detailed")))})
            m["count"] += 1
            m["cents"] += -t["amount_cents"]
            m["abs"] += abs(t["amount_cents"])
        similar = _similar_names(d["txns"])
        for key, m in by_key.items():
            if f"merchant:{key}" in marks:
                continue
            meta = d["merchants"].get(key) or {}
            if m["source"] == "plaid" and m["cents"] < 2000 and m["count"] < 3:
                continue
            model = m["source"] == "model"
            guess = {"action": "confirm", "category": m["category"], "label": tax.label(m["category"]), "path": tax.path(m["category"]),
                     "confidence": meta.get("confidence") if model else None, "source": "model" if model else m["source"]}
            unsorted = m["category"] == "other"
            options = [{"action": "category", "category": None, "label": "Choose a category"} if unsorted
                       else {"action": "confirm", "category": m["category"], "label": f"Yes, {tax.label(m['category'])}"}]
            if m["plaid"] != m["category"]:
                options.append({"action": "category", "category": m["plaid"], "label": tax.label(m["plaid"]), "basis": "the bank's category"})
            like = _like(similar, key)
            if like and like[0] not in (o["category"] for o in options) and tax.active(like[0]):
                options.append({"action": "category", "category": like[0], "label": f"{tax.label(like[0])} (like {like[1]})", "basis": "what a merchant with a similar name is filed under"})
            items.append({"kind": "merchant", "key": f"merchant:{key}", "merchant_key": key, "merchant": m["merchant"], "count": m["count"], "cents": m["cents"],
                          "category": m["category"], "path": tax.path(m["category"]), "confidence": meta.get("confidence"), "what": meta.get("what"),
                          "reason": meta.get("reason"), "source": m["source"],
                          "impact_cents": m["abs"], "impact_basis": f"{m['count']} unconfirmed charge{'s' if m['count'] != 1 else ''}, all time",
                          "guess": guess, "options": options[:3],
                          "question": f"Is {m['merchant']} {tax.label(m['category'])}?" if meta.get("what") and not unsorted else f"What is {m['merchant']}?"})
        for s in d["bills"]["unlisted_series"]:
            if f"series:{s['series_key']}" in marks or s.get("status") in ("keep", "cancelled", "notbill"):
                continue
            sub = s["kind"] == "subscription"
            items.append({"kind": "series", "key": f"series:{s['series_key']}", "series_key": s["series_key"], "merchant_key": s["merchant_key"], "merchant": s["merchant"],
                          "cents": s["typical_cents"], "cadence": s["cadence"], "due_day": s.get("due_day"), "count": s["occurrences"], "category": s["category"], "path": tax.path(s["category"]),
                          "impact_cents": s["typical_cents"] * s["occurrences"], "impact_basis": f"typical charge × {s['occurrences']} charges seen",
                          "guess": {"action": "subscription" if sub else "bill", "category": s["category"], "label": "A subscription" if sub else "A bill to track",
                                    "confidence": None, "source": "detected"},
                          "options": [{"action": "bill", "label": "Track as a bill"}, {"action": "subscription", "label": "A subscription"},
                                      {"action": "not_bill", "label": "Not a bill"}],
                          "question": f"{s['merchant']} repeats {s['cadence']} ({engine._fmt(s['typical_cents'])}). Is it a bill you want tracked?"})
        for b in d["bills"]["unmatched_bills"]:
            if f"bill:{b['id']}" in marks or b.get("paid_from"):
                continue
            q = (f"{b['label']} has not posted since {b['last_seen']}. Paid from a card or somewhere else now, or did it stop?" if b.get("stale")
                 else f"{b['label']} is on your list but not in the bank data. Paid from a card or elsewhere?")
            note = (b.get("note") or "").lower()
            hint = "card" if "card" in note else ("elsewhere" if "elsewhere" in note or "cash" in note else None)
            items.append({"kind": "bill", "key": f"bill:{b['id']}", "bill_id": b["id"], "merchant": b["label"], "cents": b.get("amount_cents") or 0, "due_day": b.get("due_day"),
                          "impact_cents": (b.get("amount_cents") or 0) * 12, "impact_basis": "yearly: the amount on your list × 12",
                          "guess": {"action": hint, "label": {"card": "Paid from a card", "elsewhere": "Paid elsewhere"}[hint], "category": None,
                                    "confidence": None, "source": "your note"} if hint else None,
                          "options": [{"action": "card", "label": "Paid from a card"}, {"action": "elsewhere", "label": "Paid elsewhere"},
                                      {"action": "remove", "label": "Remove from my list"}],
                          "stale": bool(b.get("stale")), "last_seen": b.get("last_seen"), "question": q})
        if self.cfg.receipts:
            items += [c for c in self._receipt_checks(tax) if marks.get(c["key"]) != "later"]
            items += [c for c in self._match_checks(d) if marks.get(c["key"]) != "later"]
        items += d["statement_items"]
        items.sort(key=lambda x: -x["impact_cents"])
        return {"items": items, "count": len(items), "progress": self._progress(items)}

    def _receipt_checks(self, tax) -> list[dict]:
        q = ",".join("?" * len(rcat.STATUSES))
        by_rid: dict[int, list[dict]] = {}
        for it in hubdb.rows(self.hub, f"SELECT i.* FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id WHERE r.status IN ({q}) "
                                       f"AND i.confidence='unconfirmed' ORDER BY i.receipt_id, i.line", rcat.STATUSES):
            by_rid.setdefault(it["receipt_id"], []).append(it)
        if not by_rid:
            return []
        heads = {r["id"]: r for r in hubdb.rows(self.hub, f"SELECT id, store, purchased_at, total_cents FROM receipts WHERE id IN ({','.join('?' * len(by_rid))})",
                                                tuple(by_rid))}
        food, nonfood = rcat.resolve(tax, *rcat.FOOD), rcat.resolve(tax, *rcat.NONFOOD)
        out = []
        for rid, its in by_rid.items():
            r = heads[rid]
            store = _store_label(r["store"])
            lines = []
            for it in its:
                cat = it["category"] if it["category"] in tax.nodes else None
                opts = [{"action": "category", "category": cat, "label": f"Yes, {tax.label(cat)}"}] if cat else []
                for alt in (food, nonfood):
                    if alt and alt != cat and tax.active(alt):
                        opts.append({"action": "category", "category": alt, "label": tax.label(alt)})
                basis = {"flag": "how this store's tax letter reads", "store_default": f"what {store} is filed under"}.get(it["cat_source"])
                lines.append({"id": f"{rid}:{it['line']}", "line": it["line"], "description": it["description"] or it["raw_text"],
                              "cents": _line_total(it), "category": cat, "path": tax.path(cat) if cat else None, "cat_source": it["cat_source"],
                              "confidence": "unconfirmed",
                              "guess": {"action": "category", "category": cat, "label": tax.label(cat), "confidence": None, "source": it["cat_source"],
                                        "basis": basis} if cat else None,
                              "options": opts[:3], "scopes": list(ITEM_SCOPES)})
            cents = sum(x["cents"] for x in lines)
            top = max(lines, key=lambda x: x["cents"])
            n = len(lines)
            out.append({"kind": "receipt", "key": f"receipt:{rid}", "receipt_id": rid, "merchant": store,
                        "date": (r["purchased_at"] or "")[:10] or None, "cents": cents, "count": n, "total_cents": r["total_cents"],
                        "category": top["category"], "path": top["path"],
                        "impact_cents": cents, "impact_basis": f"{n} unconfirmed line{'s' if n != 1 else ''} on this receipt, tax included",
                        "guess": top["guess"], "options": top["options"], "lines": lines,
                        "question": f"{n} line{'s' if n != 1 else ''} on your {store} receipt {'need' if n != 1 else 'needs'} a category"})
        return out

    def _progress(self, items: list[dict]) -> dict:
        done_n = done_c = 0
        for r in hubdb.rows(self.hub, "SELECT payload FROM feedback WHERE check_key IS NOT NULL AND undone_at IS NULL"):
            done_n += 1
            done_c += int((_loads(r["payload"]) or {}).get("check_impact_cents") or 0)
        total = done_c + sum(i["impact_cents"] for i in items)
        return {"done_count": done_n, "done_cents": done_c, "total_cents": total, "open_count": len(items),
                "pct": (round(100 * done_c / total) if total else (100 if not items else 0)),
                "basis": "money covered by your answers so far, out of that plus what is still open"}

    def check_action(self, key: str, body: dict) -> dict:
        action = _str(body, "action")
        kind, _, ident = key.partition(":")
        tax = hubdb.load_taxonomy(self.hub)
        if kind == "merchant":
            if action == "confirm":
                self.patch_merchant(ident, {"confirm": True})
            elif action == "refile":
                cat = _str(body, "category")
                if cat not in tax.nodes:
                    raise ApiError(400, "unknown category")
                self.patch_merchant(ident, {"category": cat})
            elif action == "later":
                pass
            else:
                raise ApiError(400, "bad action")
        elif kind == "series":
            d = self.data()
            s = next((r for r in d["recurring"] if r["series_key"] == ident), None)
            if not s:
                raise ApiError(404, "no such series")
            if action == "bill":
                self.add_bill({"label": s["merchant"], "due_day": s.get("due_day"), "amount_cents": s["typical_cents"], "variable": s["variable"],
                               "series_key": ident, "category": s["category"], "paid_from": "checking", "source": "detected"})
            elif action == "keep":
                self.mark_recurring(ident, {"status": "keep"})
            elif action == "dismiss":
                self.mark_recurring(ident, {"status": "dismiss"})
            elif action == "later":
                pass
            else:
                raise ApiError(400, "bad action")
        elif kind == "bill":
            bid = int(ident) if ident.isdigit() else -1
            if action in ("card", "elsewhere"):
                self.patch_bill(bid, {"paid_from": action})
            elif action == "match":
                self.patch_bill(bid, {"series_key": _str(body, "series_key")})
            elif action == "remove":
                self.patch_bill(bid, {"active": False})
            elif action == "later":
                pass
            else:
                raise ApiError(400, "bad action")
        elif kind in ("receipt", "match") and self.cfg.receipts:
            if action != "later":
                raise ApiError(400, "bad action")
        else:
            raise ApiError(404, "no such check")
        self.hub.execute("INSERT INTO check_marks(key, action, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET action=excluded.action, updated_at=excluded.updated_at",
                         (key, action, hubdb.now()))
        self._bump()
        return {"key": key, "action": action, "remaining": self.checks()["count"]}

    def _has_cancelled_on(self) -> bool:
        return any(r[1] == "cancelled_on" for r in self.hub.execute("PRAGMA table_info(recurring_marks)"))

    def _snap(self, keys: list[tuple]) -> list[dict]:
        out = []
        for table, key in keys:
            col = SNAP_KEYS[table]
            out.append({"table": table, "key": key, "rows": hubdb.rows(self.hub, f"SELECT * FROM {table} WHERE {col}=? ORDER BY rowid", (key,))})
        return out

    def _restore(self, entries: list[dict]) -> None:
        seen, first = set(), []
        for e in entries:
            k = (e["table"], str(e["key"]))
            if k not in seen:
                seen.add(k)
                first.append(e)
        for e in first:
            self.hub.execute(f"DELETE FROM {e['table']} WHERE {SNAP_KEYS[e['table']]}=?", (e["key"],))
        for e in first:
            table = e["table"]
            for row in e["rows"]:
                cols = list(row)
                self.hub.execute(f"INSERT INTO {table}({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", tuple(row[c] for c in cols))
            if table == "bills" and not e["rows"]:
                self._forget_bill(e["key"])

    def _fb_txn(self, d: dict, ident: str) -> tuple[dict, str]:
        part = next((x for x in d["txns"] if x.get("split_of") == ident), None)
        if part:
            return part, ident
        t = next((x for x in d["txns"] if x["transaction_id"] == ident), None)
        if not t:
            raise ApiError(404, "no such transaction")
        return t, t.get("split_of") or ident

    @staticmethod
    def _hold_of(d: dict, tid: str) -> str | None:
        """The hold a posted charge came from. Its split and folder places count for the charge, so a change clears both."""
        return next((x.get("pending_transaction_id") for x in d["txns"] if tid in (x["transaction_id"], x.get("split_of"))), None) or None

    @staticmethod
    def _shown(d: dict, mkey: str, inflow: bool) -> str | None:
        best = None
        for t in d["txns"]:
            if t["merchant_key"] != mkey or (t["amount_cents"] > 0) != inflow or t["category_source"] in ("edit", "split", "receipt"):
                continue
            if best is None or t["date"] > best["date"]:
                best = t
        return best["category"] if best else None

    def _fb_category(self, tax, body: dict) -> str:
        cat = _str(body, "category")
        if cat is None:
            raise ApiError(400, "category required")
        if cat not in tax.nodes or not tax.active(cat):
            raise ApiError(400, "unknown category")
        return cat

    def _fb_parts(self, tax, body: dict, total: int) -> list[dict]:
        parts = body.get("parts")
        if not isinstance(parts, list) or not 2 <= len(parts) <= 12:
            raise ApiError(400, "parts must be a list of 2 to 12")
        out = []
        for p in parts:
            if not isinstance(p, dict) or set(p) - {"category", "amount_cents"}:
                raise ApiError(400, "each part is {category, amount_cents}")
            cat = self._fb_category(tax, p)
            amt = _int(p, "amount_cents", required=True)
            if amt == 0:
                raise ApiError(400, "a part can't be zero")
            out.append({"category": cat, "amount_cents": amt})
        if sum(p["amount_cents"] for p in out) != abs(total):
            raise ApiError(400, "the parts must add up to the charge")
        return out

    def feedback_note(self, body: dict) -> dict:
        ident = _str(body, "id", 300)
        note = (_str(body, "note", 500) or "").strip()
        if not note:
            raise ApiError(400, "note required")
        d0 = self.data()
        t, orig = self._fb_txn(d0, ident)
        payload = {"note": note, "label": t.get("merchant")}
        self.hub.execute("BEGIN IMMEDIATE")
        try:
            entries = self._snap([("txn_overrides", orig)])
            self.patch_transaction(orig, {"note": note})
            payload["after"] = self._snap([("txn_overrides", orig)])
            summary = f"Note saved on {t['merchant']}" if t.get("merchant") else "Note saved on this charge"
            cur = self.hub.execute(
                "INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (hubdb.now(), "txn", ident, "note", json.dumps(payload), None, json.dumps({"entries": entries}), 0, 0, summary))
            fid = cur.lastrowid
            self._agent_audit_row(1, str(fid))
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            raise
        checks = self.checks()
        return {"id": fid, "target": "txn", "action": "note", "summary": summary, "check_key": None,
                "applied": {"transactions": 0, "cents": 0, "months": []},
                "safe_delta_cents": 0, "spend_delta_cents": 0, "undo": True,
                "remaining_checks": checks["count"], "progress": checks["progress"]}

    def feedback_rule(self, body: dict) -> dict:
        pattern = (_str(body, "pattern", 200) or "").strip()
        if len(pattern) < 2:
            raise ApiError(400, "pattern too short")
        cat = _str(body, "category") or None
        tax = hubdb.load_taxonomy(self.hub)
        if cat and (cat not in tax.nodes or not tax.active(cat)):
            raise ApiError(400, "unknown category")
        field = _str(body, "field") or "any"
        if field not in ("any", "name", "merchant"):
            raise ApiError(400, "bad field")
        self.hub.execute("BEGIN IMMEDIATE")
        try:
            rule = self.add_rule({"pattern": pattern, "category": cat, "field": field})
            entry = {"table": "rules", "key": rule["id"], "rows": []}
            payload = {"pattern": pattern, "category": cat, "field": field, "rule_id": rule["id"],
                       "after": self._snap([("rules", rule["id"])])}
            label = tax.label(cat) if cat else "no category"
            summary = f"Rule added: {pattern} -> {label}"
            cur = self.hub.execute(
                "INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (hubdb.now(), "rule", str(rule["id"]), "create", json.dumps(payload), None,
                 json.dumps({"entries": [entry]}), 0, 0, summary))
            fid = cur.lastrowid
            self._agent_audit_row(1, str(fid))
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            raise
        checks = self.checks()
        return {"id": fid, "target": "rule", "action": "create", "summary": summary, "rule_id": rule["id"],
                "check_key": None, "applied": {"transactions": 0, "cents": 0, "months": []},
                "safe_delta_cents": 0, "spend_delta_cents": 0, "undo": True,
                "remaining_checks": checks["count"], "progress": checks["progress"]}

    def feedback(self, body: dict) -> dict:
        unknown = sorted(set(body) - FB_KEYS)
        if unknown:
            raise ApiError(400, f"unknown field {unknown[0][:40]}")
        target, ident, action = _str(body, "target", 20), _str(body, "id", 300), _str(body, "action", 20)
        if target not in FB_ACTIONS:
            raise ApiError(400, "bad target")
        if not ident and target not in ("folder", "rule"):
            raise ApiError(400, "id required")
        if action not in FB_ACTIONS[target]:
            raise ApiError(400, "that action does not fit that target")
        if target == "folder":
            return self.feedback_folder(body)
        if target == "rule":
            return self.feedback_rule(body)
        if target == "txn" and action == "note":
            return self.feedback_note(body)
        stray = sorted(FOLDER_KEYS & set(body))
        if stray:
            raise ApiError(400, f"{stray[0]} is only for folders")
        if body.get("bill_id") is not None and (target, action) != ("statement", "map"):
            raise ApiError(400, "bill_id is only for mapping a statement")
        if target == "item":
            return self.feedback_item(body)
        if target == "receipt":
            return self.feedback_receipt(body)
        scope = _str(body, "scope", 10)
        if target != "txn" and scope not in (None, "merchant"):
            raise ApiError(400, "scope is for transactions")
        scope = scope or "merchant"
        if scope not in ("merchant", "this"):
            raise ApiError(400, "bad scope")
        check_key = _str(body, "check_key", 400)
        d0 = self.data()
        tax = d0["tax"]
        open_items = {i["key"]: i for i in self.checks()["items"]}
        if check_key is not None and check_key not in open_items:
            raise ApiError(409, "that check is already answered")
        payload: dict = {"scope": scope if target == "txn" and action not in ("split", "unsplit") else None}
        touch: list[tuple] = []
        candidate = None
        cat_label = None

        if target == "txn":
            t, orig = self._fb_txn(d0, ident)
            amount = d0["bank_amounts"].get(orig, t["amount_cents"])
            inflow = amount > 0
            mkey = t["merchant_key"]
            payload["label"] = t["merchant"]
            is_split = bool(t.get("split_of"))
            if action in ("split", "unsplit"):
                if action == "split":
                    parts = self._fb_parts(tax, body, amount)
                    payload["parts"] = parts
                elif orig not in d0["splits"] and not is_split:
                    raise ApiError(409, "not split")
                touch = [("txn_splits", i) for i in (orig, self._hold_of(d0, orig)) if i]

                def apply():
                    for _, i in [k for k in touch if k[0] == "txn_splits"]:
                        self.hub.execute("DELETE FROM txn_splits WHERE transaction_id=?", (i,))
                    if action == "split":
                        stamp = hubdb.now()
                        for k, p in enumerate(parts, 1):
                            self.hub.execute("INSERT INTO txn_splits(transaction_id, part, category, amount_cents, created_at) VALUES(?,?,?,?,?)",
                                             (orig, k, p["category"], p["amount_cents"], stamp))
            else:
                if scope == "this" and is_split:
                    raise ApiError(400, "edit the split instead")
                if action == "confirm":
                    cat = t["category"] if scope == "this" else (self._shown(d0, mkey, inflow) or t["category"])
                elif action == "category":
                    cat = self._fb_category(tax, body)
                elif action == "transfer":
                    cat = "transfer.own"
                elif action == "ignore":
                    cat = "transfer.ignored"
                else:
                    if not inflow:
                        raise ApiError(400, "only money coming in can be a refund")
                    cat = self._fb_category(tax, body) if body.get("category") is not None else self._shown(d0, mkey, False)
                    if cat is None:
                        raise ApiError(400, "pick the category this refunds")
                    if tax.role(cat) not in OUTFLOW_ROLES:
                        raise ApiError(400, "a refund nets against a spending category")
                if cat not in tax.nodes or not tax.active(cat):
                    raise ApiError(400, "unknown category")
                cat_label = tax.label(cat)
                payload["category"] = cat
                if scope == "this":
                    touch = [("txn_overrides", orig)]

                    def apply():
                        self.patch_transaction(orig, {"category": cat})
                else:
                    rk = engine.rule_key(mkey, inflow)
                    touch = [("merchants", rk)]
                    candidate = None if inflow else f"merchant:{mkey}"

                    def apply():
                        self.patch_merchant(rk, {"category": cat})
        elif target == "merchant":
            rows = [x for x in d0["txns"] if x["merchant_key"] == ident]
            if not rows:
                raise ApiError(404, "no such merchant")
            payload["label"] = rows[0]["merchant"]
            if action == "confirm":
                cat = self._shown(d0, ident, False) or self._shown(d0, ident, True) or rows[0]["category"]
            else:
                cat = {"transfer": "transfer.own", "ignore": "transfer.ignored"}.get(action) or self._fb_category(tax, body)
            cat_label = tax.label(cat)
            payload["category"] = cat
            touch = [("merchants", ident)]
            candidate = f"merchant:{ident}"

            def apply():
                self.patch_merchant(ident, {"category": cat, **({"confirm": True} if action == "confirm" else {})})
        elif target == "series":
            s = next((r for r in d0["recurring"] if r["series_key"] == ident), None)
            if not s:
                raise ApiError(404, "no such series")
            payload["label"] = s["merchant"]
            candidate = f"series:{ident}"
            if action == "bill":
                if self.hub.execute("SELECT 1 FROM bills WHERE series_key=? AND active=1", (ident,)).fetchone():
                    raise ApiError(409, "already on your list")

                def apply():
                    b = self.add_bill({"label": s["merchant"][:60], "due_day": s.get("due_day"), "amount_cents": s["typical_cents"], "variable": s["variable"],
                                       "series_key": ident, "category": s["category"], "paid_from": "checking", "source": "detected"})
                    return [("bills", b["id"])]
            else:
                touch = [("recurring_marks", ident)]
                cur = self.hub.execute("SELECT * FROM recurring_marks WHERE series_key=?", (ident,)).fetchone()
                row = dict(cur) if cur else {"status": "", "note": None, "kind": None}
                if action == "subscription":
                    row["kind"] = "subscription"
                else:
                    row["status"] = {"not_bill": "notbill", "cancelled": "cancelled", "keep": "keep"}[action]

                if self._has_cancelled_on():
                    was = dict(cur) if cur else {}
                    row["cancelled_on"] = (was.get("cancelled_on") or _today().isoformat()) if row["status"] == "cancelled" and was.get("status") == "cancelled" \
                        else (_today().isoformat() if row["status"] == "cancelled" else None)

                def apply():
                    self.hub.execute("INSERT INTO recurring_marks(series_key, status, note, updated_at, kind) VALUES(?,?,?,?,?) "
                                     "ON CONFLICT(series_key) DO UPDATE SET status=excluded.status, note=excluded.note, updated_at=excluded.updated_at, kind=excluded.kind",
                                     (ident, row["status"] or "", row["note"], hubdb.now(), row["kind"]))
                    if "cancelled_on" in row:
                        self.hub.execute("UPDATE recurring_marks SET cancelled_on=? WHERE series_key=?", (row["cancelled_on"], ident))
        elif target == "statement":
            st_rows = [s for s in statements.load(self.hub) if s["biller_key"] == ident]
            if not st_rows:
                raise ApiError(404, "no such biller")
            cur_p = statements.periods(st_rows)[ident][-1]
            payload["label"] = cur_p["label"]
            candidate = statements.CHECK_PREFIX + ident
            if action == "map":
                bid = _int(body, "bill_id", required=True)
                b = self.hub.execute("SELECT * FROM bills WHERE id=? AND active=1", (bid,)).fetchone()
                if not b:
                    raise ApiError(404, "no such bill")
                cat_label = b["label"]
                touch = [("bills", bid)] + [("bills", r[0]) for r in self.hub.execute("SELECT id FROM bills WHERE statement_key=? AND id!=?", (ident, bid))]

                def apply():
                    stamp = hubdb.now()
                    self.hub.execute("UPDATE bills SET statement_key=NULL, updated_at=? WHERE statement_key=? AND id!=?", (stamp, ident, bid))
                    self.hub.execute("UPDATE bills SET statement_key=?, updated_at=? WHERE id=?", (ident, stamp, bid))
            elif action == "new":
                due = cur_p["due_date"]

                def apply():
                    nb = self.add_bill({"label": cur_p["label"][:60], "due_day": int(due[8:10]) if due else None, "source": "statement"})
                    self.hub.execute("UPDATE bills SET statement_key=? WHERE id=?", (ident, nb["id"]))
                    return [("bills", nb["id"])]
            else:
                if candidate not in open_items:
                    raise ApiError(409, "that check is already answered")

                def apply():
                    return None
        else:
            bid = int(ident) if ident.isdigit() and len(ident) < 12 else -1
            b = self.hub.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone()
            if not b:
                raise ApiError(404, "no such bill")
            payload["label"] = b["label"]
            touch = [("bills", bid)]
            candidate = f"bill:{bid}"

            def apply():
                self.patch_bill(bid, {"active": False} if action == "remove" else {"paid_from": action})

        if target == "txn" and action in ("split", "unsplit"):
            rl = self.hub.execute("SELECT receipt_id FROM receipt_links WHERE transaction_id=? AND state='linked'", (orig,)).fetchone()
            if rl:
                touch += [("receipt_links", rl[0]), ("receipts", rl[0])]
                inner = apply

                def apply():
                    inner()
                    self._keep_user(rl[0], orig)
        if check_key is None and candidate in open_items:
            check_key = candidate
        if check_key:
            touch.append(("check_marks", check_key))
            payload["check_impact_cents"] = open_items[check_key]["impact_cents"]

        self.hub.execute("BEGIN IMMEDIATE")
        try:
            entries = self._snap(touch)
            inserted = apply() or []
            entries += [{"table": tbl, "key": key, "rows": []} for tbl, key in inserted]
            if check_key:
                self.hub.execute("INSERT INTO check_marks(key, action, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET action=excluded.action, updated_at=excluded.updated_at",
                                 (check_key, action, hubdb.now()))
            self._bump()
            d1 = self.data()
            imp = _impact(d0, d1, ident if target == "series" else None)
            payload.update({"safe_delta_cents": imp["safe_delta_cents"], "spend_delta_cents": imp["spend_delta_cents"], "months": imp["months"],
                            "after": self._snap([(e["table"], e["key"]) for e in entries])})
            summary = _summary(target, action, scope, imp, cat_label, len(payload.get("parts") or []))
            cur = self.hub.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (hubdb.now(), target, ident, action, json.dumps(payload), check_key, json.dumps({"entries": entries}),
                                    imp["transactions"], imp["cents"], summary))
            fid = cur.lastrowid
            self._agent_audit_row(imp["transactions"], str(fid))
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            self._bump()
            raise
        checks = self.checks()
        return {"id": fid, "target": target, "action": action, "summary": summary, "check_key": check_key,
                "applied": {"transactions": imp["transactions"], "cents": imp["cents"], "months": imp["months"]},
                "safe_delta_cents": imp["safe_delta_cents"], "spend_delta_cents": imp["spend_delta_cents"], "undo": True,
                "remaining_checks": checks["count"], "progress": checks["progress"]}

    def _folder_name(self, d: dict, body: dict, viewer: int, keep: int | None = None) -> str:
        name = " ".join((_str(body, "name", 200) or "").split())
        if not name:
            raise ApiError(400, "name required")
        if len(name) > foldersmod.NAME_MAX:
            raise ApiError(400, f"a folder name is at most {foldersmod.NAME_MAX} characters")
        if not foldersmod.fold(name):
            raise ApiError(400, "a folder name needs a letter or a digit")
        if any(foldersmod.fold(f["name"]) == foldersmod.fold(name) and f["id"] != keep for f in self._folders(d, viewer)):
            raise ApiError(409, f"you already have a folder called {name}")
        return name

    def _member_ref(self, d: dict, kind: str, ref: str) -> str:
        if kind == "category":
            if ref not in d["tax"].nodes or not d["tax"].active(ref):
                raise ApiError(400, "unknown category")
        elif kind == "merchant":
            if not any(t["merchant_key"] == ref for t in d["txns"]):
                raise ApiError(404, "no such merchant")
        elif kind == "series":
            if ref not in d["folders"]["ctx"]["series"]:
                raise ApiError(404, "no such series")
        elif kind == "bill":
            if not (ref.isdigit() and len(ref) < 12 and self.hub.execute("SELECT 1 FROM bills WHERE id=? AND active=1", (int(ref),)).fetchone()):
                raise ApiError(404, "no such bill")
            ref = str(int(ref))
        elif kind == "rule":
            if not (ref.isdigit() and len(ref) < 12 and self.hub.execute("SELECT 1 FROM rules WHERE id=?", (int(ref),)).fetchone()):
                raise ApiError(404, "no such rule")
            ref = str(int(ref))
        elif not any(ref in (t["transaction_id"], t.get("split_of")) for t in d["txns"]):
            raise ApiError(404, "no such transaction")
        return ref

    def feedback_folder(self, body: dict, viewer: int = foldersmod.VIEWER) -> dict:
        stray = sorted(set(body) - {"target", "action", "id"} - FOLDER_KEYS)
        if stray:
            raise ApiError(400, f"{stray[0][:40]} is not for folders")
        action = _str(body, "action", 20)
        d0 = self.data()
        stamp = hubdb.now()
        touch: list[tuple] = []
        payload: dict = {}
        fid: int | None = None
        member = None
        if action == "create":
            name = self._folder_name(d0, body, viewer)
            slug = foldersmod.unique_slug(self.hub, viewer, name)
            sort = (self.hub.execute("SELECT max(sort) FROM folders WHERE owner_id=?", (viewer,)).fetchone()[0] or 0) + 1
            payload["label"] = name

            def apply():
                new = self.hub.execute("INSERT INTO folders(owner_id, visibility, slug, name, sort, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                                       (viewer, "private", slug, name, sort, stamp, stamp)).lastrowid
                return [("folders", new), ("folder_members", new)]
        elif action == "reorder":
            slugs = body.get("slugs")
            if not isinstance(slugs, list) or not 1 <= len(slugs) <= 200 or not all(isinstance(x, str) for x in slugs) or len(set(slugs)) != len(slugs):
                raise ApiError(400, "slugs must be a list of distinct folder slugs")
            live = self._folders(d0, viewer)
            first = [self._folder(d0, x, viewer) for x in slugs]
            if any(f.get("archived_at") for f in first):
                raise ApiError(409, "that folder is archived")
            order = first + [f for f in live if f["id"] not in {g["id"] for g in first}]
            touch = [("folders", f["id"]) for f in order]
            slug = "*"
            payload["label"] = "Folders"

            def apply():
                for k, f in enumerate(order, 1):
                    self.hub.execute("UPDATE folders SET sort=?, updated_at=? WHERE id=?", (k, stamp, f["id"]))
        else:
            slug = _str(body, "slug", 64) or _str(body, "id", 64)
            if not slug:
                raise ApiError(400, "slug required")
            f = self._folder(d0, slug, viewer)
            fid = f["id"]
            if f.get("archived_at"):
                raise ApiError(409, "that folder is archived")
            payload["label"] = f["name"]
            if action == "rename":
                name = self._folder_name(d0, body, viewer, keep=fid)
                payload.update({"from": f["name"], "to": name})
                touch = [("folders", fid)]

                def apply():
                    self.hub.execute("UPDATE folders SET name=?, updated_at=? WHERE id=?", (name, stamp, fid))
            elif action == "archive":
                touch = [("folders", fid)]

                def apply():
                    self.hub.execute("UPDATE folders SET archived_at=?, updated_at=? WHERE id=?", (stamp, stamp, fid))
            else:
                kind, ref = _str(body, "kind", 20), _str(body, "ref", 300)
                if kind not in foldersmod.KINDS:
                    raise ApiError(400, "kind must be one of " + ", ".join(foldersmod.KINDS))
                if not ref:
                    raise ApiError(400, "ref required")
                have = {(m["kind"], m["ref"]): m for m in d0["folders"]["members"].get(fid, [])}
                if action == "remove":
                    if body.get("mode") is not None:
                        raise ApiError(400, "remove takes no mode")
                    member = have.get((kind, ref))
                    if not member:
                        raise ApiError(404, "not in this folder")

                    whole, tilde, part = ref.partition("~")
                    hold = self._hold_of(d0, whole) if kind == "txn" else None

                    def apply():
                        self.hub.execute("DELETE FROM folder_members WHERE folder_id=? AND kind=? AND ref IN (?,?)", (fid, kind, ref, hold and hold + tilde + part))
                else:
                    mode = _str(body, "mode", 10) or "in"
                    if mode not in foldersmod.MODES:
                        raise ApiError(400, "mode must be in or out")
                    if mode == "out" and kind != "txn":
                        raise ApiError(400, "only a single charge can be left out")
                    ref = self._member_ref(d0, kind, ref)
                    cur = have.get((kind, ref))
                    if cur and cur["mode"] == mode:
                        raise ApiError(409, "already left out of this folder" if mode == "out" else "already in this folder")
                    member = {"kind": kind, "ref": ref, "mode": mode}

                    def apply():
                        self.hub.execute("INSERT INTO folder_members(folder_id, kind, ref, mode, created_at, created_by) VALUES(?,?,?,?,?,?) "
                                         "ON CONFLICT(folder_id, kind, ref) DO UPDATE SET mode=excluded.mode, created_at=excluded.created_at, "
                                         "created_by=excluded.created_by", (fid, kind, ref, mode, stamp, "user"))
                touch = [("folder_members", fid)]
                payload.update({"kind": kind, "ref": ref, "mode": member["mode"] if action == "add" else member.get("mode")})
                payload["member"] = self._member_view(d0, member, self._merchant_labels(d0))[0]

        self.hub.execute("BEGIN IMMEDIATE")
        try:
            entries = self._snap(touch)
            inserted = apply() or []
            entries += [{"table": tbl, "key": key, "rows": []} for tbl, key in inserted]
            if action == "create":
                fid = inserted[0][1]
            self._bump()
            d1 = self.data()
            m0 = set(d0["folders"]["membership"].get(fid, ())) if fid else set()
            m1 = set(d1["folders"]["membership"].get(fid, ())) if fid else set()
            moved = [d1["folders"]["rows"].get(i) or d0["folders"]["rows"][i] for i in m0 ^ m1]
            charges = {foldersmod.bank_id(t) for t in moved}
            cents = sum(abs(t["amount_cents"]) for t in moved)
            imp = _impact(d0, d1)
            payload.update({"entered": len(m1 - m0), "left": len(m0 - m1), "after": self._snap([(e["table"], e["key"]) for e in entries])})
            n = len(charges)
            what = f"{n} charge{'s' if n != 1 else ''} ({engine._fmt(cents)})"
            if action == "create":
                summary = f"Made the folder {payload['label']}"
            elif action == "rename":
                summary = f"Renamed {payload['from']} to {payload['to']}"
            elif action == "archive":
                summary = f"Archived {payload['label']}; Undo brings it back"
            elif action == "reorder":
                summary = "Folders reordered"
            elif action == "remove":
                summary = f"Removed {payload['member']} from {payload['label']}" + (f": {what} left it" if n else "")
            elif member["mode"] == "out":
                summary = f"Left out of {payload['label']}: {payload['member']}" + (f", {what}" if n else "")
            else:
                summary = f"Added {payload['member']} to {payload['label']}: " + (what if n else "no charges yet")
            folder = next(f for f in d1["folders"]["folders"] if f["id"] == fid) if fid else None
            cur = self.hub.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (stamp, "folder", folder["slug"] if folder else slug, action, json.dumps(payload), None,
                                    json.dumps({"entries": entries}), n, cents, summary))
            fb_id = cur.lastrowid
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            self._bump()
            raise
        checks = self.checks()
        return {"id": fb_id, "target": "folder", "action": action, "summary": summary, "check_key": None,
                "applied": {"transactions": n, "cents": cents, "months": sorted({t["date"][:7] for t in moved})},
                "safe_delta_cents": imp["safe_delta_cents"], "spend_delta_cents": imp["spend_delta_cents"], "undo": True,
                "remaining_checks": checks["count"], "progress": checks["progress"],
                "folder": {"id": folder["id"], "slug": folder["slug"], "name": folder["name"], "archived": bool(folder.get("archived_at"))} if folder else None}

    def feedback_item(self, body: dict) -> dict:
        if not self.cfg.receipts:
            raise ApiError(404, "not found")
        m = re.fullmatch(r"(\d{1,12}):(\d{1,5})", _str(body, "id", 40) or "")
        if not m:
            raise ApiError(404, "no such receipt line")
        rid, line = int(m.group(1)), int(m.group(2))
        scope = _str(body, "scope", 12)
        if scope not in ITEM_SCOPES:
            raise ApiError(400, "scope must be this, store or everywhere")
        tax = hubdb.load_taxonomy(self.hub)
        cat = self._fb_category(tax, body)
        r = self.hub.execute("SELECT id, store, status, checks FROM receipts WHERE id=?", (rid,)).fetchone()
        it = self.hub.execute("SELECT * FROM receipt_items WHERE receipt_id=? AND line=?", (rid, line)).fetchone() if r else None
        if not it:
            raise ApiError(404, "no such receipt line")
        if r["status"] not in rcat.STATUSES:
            raise ApiError(409, "this receipt's amounts are not proven yet")
        it = dict(it)
        rule = None
        if scope != "this":
            key = rcat.line_key(it)
            store = r["store"] or "generic"
            if scope == "store" and _upc_ok(it.get("upc")) and rcat.upc_confirmed(_loads(r["checks"]), line):
                rule = ("upc", store, it["upc"])
            elif not key:
                raise ApiError(400, "this line has no name to learn from; teach this line only")
            else:
                rule = ("store_name", store, key) if scope == "store" else ("name", "", key)
        check_key = _str(body, "check_key", 400)
        open_items = {i["key"]: i for i in self.checks()["items"]}
        if check_key is not None and check_key != f"receipt:{rid}":
            raise ApiError(400, "that check is about something else")
        if check_key is not None and check_key not in open_items:
            raise ApiError(409, "that check is already answered")
        if check_key is None and f"receipt:{rid}" in open_items:
            check_key = f"receipt:{rid}"
        defaults = rcat.defaults_from_txns(self.data()["txns"])
        label = it.get("description") or it.get("raw_text") or "this line"
        payload = {"scope": scope, "category": cat, "label": label[:60], "receipt_id": rid, "line": line,
                   "rule": {"scope": rule[0], "store": rule[1]} if rule else None}
        self.hub.execute("BEGIN IMMEDIATE")
        try:
            entries = self._snap([("receipt_items", rid)] + ([("check_marks", check_key)] if check_key else []))
            if check_key:
                payload["check_impact_cents"] = _line_total(it)
            stale = {(k, c[0]): c[1:] for k, cs in rcat.plan(self.hub, tax, defaults).items() for c in cs}
            if rule:
                old = self.hub.execute("SELECT id FROM item_rules WHERE scope=? AND store=? AND key=?", rule).fetchone()
                if old:
                    entries += self._snap([("item_rules", old["id"])])
                    self.hub.execute("UPDATE item_rules SET category=?, source='user' WHERE id=?", (cat, old["id"]))
                else:
                    new = self.hub.execute("INSERT INTO item_rules(scope, store, key, category, created_at, source) VALUES(?,?,?,?,?,?)",
                                           (*rule, cat, hubdb.now(), "user")).lastrowid
                    entries.append({"table": "item_rules", "key": new, "rows": []})
                if it.get("cat_source") == "line":
                    self.hub.execute("UPDATE receipt_items SET cat_source=NULL WHERE receipt_id=? AND line=?", (rid, line))
            else:
                self.hub.execute("UPDATE receipt_items SET category=?, cat_source='line', confidence='rule' WHERE receipt_id=? AND line=?",
                                 (cat, rid, line))
            changes = {}
            for k, cs in rcat.plan(self.hub, tax, defaults).items():
                mine = [c for c in cs if stale.get((k, c[0])) != c[1:]]
                if mine:
                    changes[k] = mine
            entries += self._snap([("receipt_items", k) for k in sorted(changes) if k != rid])
            rcat.write(self.hub, changes)
            entries += self._recut({rid} | set(changes), tax)
            if check_key:
                self.hub.execute("INSERT INTO check_marks(key, action, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET action=excluded.action, updated_at=excluded.updated_at",
                                 (check_key, "category", hubdb.now()))
            after = self._snap([(e["table"], e["key"]) for e in entries])
            n_lines, cents, receipts = _item_changes(entries, after)
            payload.update({"lines": n_lines, "receipts": receipts, "after": after})
            where = {"this": "this line only", "store": f"at {_store_label(r['store'])}", "everywhere": "everywhere"}[scope]
            summary = (f"Filed as {tax.label(cat)} ({where}): applied to {n_lines} line{'s' if n_lines != 1 else ''} "
                       f"on {receipts} receipt{'s' if receipts != 1 else ''}") if n_lines else \
                f"Already filed as {tax.label(cat)}" if scope == "this" else \
                f"Saved as {tax.label(cat)} ({where}) for future receipts; no lines changed"
            fid = self.hub.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (hubdb.now(), "item", f"{rid}:{line}", "category", json.dumps(payload), check_key, json.dumps({"entries": entries}),
                                    n_lines, cents, summary)).lastrowid
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            raise
        finally:
            self._bump()
        checks = self.checks()
        return {"id": fid, "target": "item", "action": "category", "summary": summary, "check_key": check_key,
                "applied": {"lines": n_lines, "receipts": receipts, "cents": cents}, "undo": True,
                "remaining_checks": checks["count"], "progress": checks["progress"]}

    def _bank(self, tax) -> dict[str, dict]:
        return rmatch.view(self.hub, self.money.transactions(), tax)

    def _keep_user(self, rid: int, tid: str) -> None:
        self.hub.execute("DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt'", (rid,))
        self.hub.execute("UPDATE receipt_links SET category=NULL, updated_at=? WHERE receipt_id=? AND transaction_id=?", (hubdb.now(), rid, tid))
        r = self.hub.execute("SELECT checks FROM receipts WHERE id=?", (rid,)).fetchone()
        chk = _loads(r["checks"]) or {}
        chk["match"] = {**(chk.get("match") or {}), "kept": True}
        self.hub.execute("UPDATE receipts SET checks=?, updated_at=? WHERE id=?", (json.dumps(chk), hubdb.now(), rid))

    def _recut(self, rids: set[int], tax) -> list[dict]:
        entries: list[dict] = []
        bank = None
        for rid in sorted(rids):
            r = self.hub.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
            ln = self.hub.execute("SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='linked'", (rid,)).fetchone()
            if not r or not ln or not engine.receipt_counts(dict(r)) or (rmatch.match_info(dict(r)) or {}).get("kept"):
                continue
            bank = bank if bank is not None else self._bank(tax)
            t = bank.get(ln[0])
            w = rmatch.want_linked(self.hub, dict(r), t, tax, rmatch.match_info(dict(r))) if t else None
            if w is None:
                continue
            snap = self._snap([("txn_splits", ln[0]), ("receipt_links", rid), ("receipts", rid)])
            if rmatch.settle(self.hub, rid, w):
                entries += snap
        return entries

    def _match_checks(self, d: dict) -> list[dict]:
        tax = d["tax"]
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        view = {}
        for t in d["txns"]:
            view.setdefault(t.get("split_of") or t["transaction_id"], t)
        out = []
        for r in hubdb.rows(self.hub, "SELECT id, store, purchased_at, total_cents, checks FROM receipts WHERE status='asked' AND duplicate_of IS NULL ORDER BY id"):
            m = (_loads(r["checks"]) or {}).get("match")
            if not isinstance(m, dict):
                continue
            rid, store, total = r["id"], _store_label(r["store"]), r["total_cents"] or 0
            cands = []
            for ln in hubdb.rows(self.hub, "SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='asked' ORDER BY transaction_id", (rid,)):
                t = view.get(ln["transaction_id"])
                if t:
                    cands.append({"action": "link", "id": f"{rid}:{ln['transaction_id']}", "transaction_id": ln["transaction_id"],
                                  "label": f"{t['merchant']} · {t['date']} · {names.get(t['account_id']) or 'account'}" + (" · pending" if t["pending"] else ""),
                                  "merchant": t["merchant"], "date": t["date"], "amount_cents": d["bank_amounts"].get(ln["transaction_id"], t["amount_cents"]),
                                  "pending": bool(t["pending"])})
            reason = m.get("reason")
            if reason in ("user_split", "user_category") and cands:
                c = cands[0]
                what = "split" if reason == "user_split" else "category"
                question = (f"You {'split' if what == 'split' else 'filed'} this {store} charge yourself. Use the receipt's {what} instead?")
                options = [{**c, "label": f"Use the receipt's {what}"}, {"action": "keep_mine", "id": c["id"], "label": f"Keep my {what}"}]
            elif reason == "amount" and cands:
                question = (f"The {store} charge you picked posted at a different amount than the receipt. Not this charge, or keep "
                            "waiting for the bank to correct it?")
                options = [{"action": "none", "id": str(rid), "label": "Not this charge"}, {"action": "later", "label": "Keep waiting"}]
            elif reason == "lines" and cands:
                question = (f"Your {store} receipt has a return or coupon that leaves a category below zero. Match it to this charge "
                            "and net it into the biggest category?")
                options = [{**cands[0], "label": "Yes, match it"}, {"action": "none", "id": str(rid), "label": "Not this charge"}]
            else:
                if cands:
                    question = f"Which charge is your {store} receipt?"
                else:
                    question = f"Your {store} charge left the bank's list; no posted charge matches it yet"
                options = cands + [{"action": "none", "id": str(rid), "label": "None of these" if cands else "Stop looking"}]
            out.append({"kind": "match", "key": f"match:{rid}", "receipt_id": rid, "merchant": store, "date": (r["purchased_at"] or "")[:10] or None,
                        "cents": total, "total_cents": total, "count": len(cands), "category": None, "path": None, "reason": reason,
                        "pending_snapshot": bool(m.get("pending")), "impact_cents": total, "impact_basis": "the receipt's total",
                        "guess": None, "options": options, "candidates": cands, "question": question})
        return out

    def feedback_receipt(self, body: dict) -> dict:
        if not self.cfg.receipts:
            raise ApiError(404, "not found")
        action = _str(body, "action", 20)
        m = re.fullmatch(r"(\d{1,12})(?::(.{1,250}))?", _str(body, "id", 300) or "")
        if not m:
            raise ApiError(404, "no such receipt")
        rid, tid = int(m.group(1)), m.group(2)
        if (tid is None) != (action in ("none", "unlink", "keep_photo")):
            raise ApiError(400, "link and keep_mine name a charge (receipt:charge); the others name the receipt only")
        if any(body.get(k) is not None for k in ("scope", "category", "parts")):
            raise ApiError(400, "scope, category and parts are not for a receipt")
        row = self.hub.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
        if not row:
            raise ApiError(404, "no such receipt")
        r = dict(row)
        tax = hubdb.load_taxonomy(self.hub)
        d0 = self.data()
        check_key = _str(body, "check_key", 400)
        open_items = {i["key"]: i for i in self.checks()["items"]}
        own = f"match:{rid}"
        if check_key is not None and check_key != own:
            raise ApiError(400, "that check is about something else")
        if check_key is not None and check_key not in open_items:
            raise ApiError(409, "that check is already answered")
        if check_key is None and own in open_items and action in ("link", "keep_mine", "none"):
            check_key = own
        links = {x["transaction_id"]: x for x in hubdb.rows(self.hub, "SELECT * FROM receipt_links WHERE receipt_id=?", (rid,))}
        info = rmatch.match_info(r) or {}
        touch: list[tuple] = [("receipts", rid), ("receipt_links", rid), ("receipt_items", rid)]
        store = _store_label(r["store"])
        payload: dict = {"receipt_id": rid, "label": store}
        bank = self._bank(tax)
        counting = engine.receipt_counts(r) and r["status"] in rmatch.COUNTING

        if action in ("link", "keep_mine"):
            if not counting:
                raise ApiError(409, "this receipt does not count (a duplicate, deleted, or not read yet)")
            if any(x["state"] == "linked" for x in links.values()):
                raise ApiError(409, "undo the receipt's match first")
            t = bank.get(tid)
            if not t:
                raise ApiError(404, "no such transaction")
            if t["amount_cents"] != -(r["total_cents"] or 0):
                raise ApiError(400, "that charge is not the receipt's total")
            if rmatch.lines_total(self.hub, rid) != r["total_cents"]:
                raise ApiError(409, "this receipt's lines don't add up to its total yet")
            if tid in rmatch.claimed(self.hub, rid):
                raise ApiError(409, "that charge already has a receipt")
            payload.update({"transaction_id": tid, "merchant": t["merchant"]})
            touch += [("txn_splits", tid), ("txn_overrides", tid), ("settings", rmatch.STORE_MAP)]
            if action == "keep_mine":
                if (links.get(tid) or {}).get("state") != "asked" or info.get("reason") not in ("user_split", "user_category"):
                    raise ApiError(409, "nothing of yours to keep on that charge")
                want = {"status": "linked", "rows": {tid: ("linked", None, t)}, "parts": [], "match": {"reason": info["reason"], "kept": True}}
            elif t["pending"]:
                want = {"status": "pending_hint", "rows": {tid: ("pending_hint", None, t)}, "parts": [], "match": {"by": "user"}}
            else:
                want = rmatch.want_linked(self.hub, r, t, tax, {"by": "user"}) or rmatch.want_linked(self.hub, r, t, tax, {"by": "user", "netted": True})
                if want is None:
                    raise ApiError(409, "this receipt's lines can't make that charge")

            def apply():
                if want["status"] == "linked" and action == "link":
                    kind, user_cat = rmatch.user_edit(self.hub, tid)
                    one = next(iter(want["rows"].values()))[1]
                    replaced = {}
                    if kind == "split":
                        replaced["txn_splits"] = hubdb.rows(self.hub, "SELECT * FROM txn_splits WHERE transaction_id=? AND source != 'receipt' ORDER BY rowid", (tid,))
                        self.hub.execute("DELETE FROM txn_splits WHERE transaction_id=? AND source != 'receipt'", (tid,))
                    if kind == "category" and not (one and tax.normalise(user_cat) == one):
                        replaced["category"] = user_cat
                        self.hub.execute("UPDATE txn_overrides SET category=NULL WHERE transaction_id=?", (tid,))
                    if replaced:
                        want["match"] = {**want["match"], "replaced": replaced}
                rmatch.settle(self.hub, rid, want)
                if action == "link" and not rmatch.store_match(r["store"], t, rmatch.learned(self.hub)):
                    rmatch.learn(self.hub, r["store"], t["merchant_key"])
        elif action == "none":
            asked = [k for k, x in links.items() if x["state"] == "asked"]
            if r["status"] != "asked" or not info or info.get("reason") in ("user_split", "user_category"):
                raise ApiError(409, "no question about this receipt's charge is open")
            payload["rejected"] = len(asked)

            def apply():
                stamp = hubdb.now()
                for k in asked:
                    self.hub.execute("UPDATE receipt_links SET state='rejected', updated_at=? WHERE receipt_id=? AND transaction_id=?", (stamp, rid, k))
                rmatch.settle(self.hub, rid, rmatch.NOTHING, stamp)
        elif action == "unlink":
            live = [x for x in links.values() if x["state"] in rmatch.LIVE]
            if not live:
                raise ApiError(409, "this receipt is not matched to a charge")
            tid = live[0]["transaction_id"]
            touch += [("txn_splits", tid), ("txn_overrides", tid)]
            replaced = info.get("replaced") or {}
            payload.update({"transaction_id": tid, "restored": bool(replaced)})

            def apply():
                stamp = hubdb.now()
                self.hub.execute("DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt'", (rid,))
                if replaced.get("txn_splits") and not self.hub.execute("SELECT 1 FROM txn_splits WHERE transaction_id=?", (tid,)).fetchone():
                    for row in replaced["txn_splits"]:
                        cols = list(row)
                        self.hub.execute(f"INSERT INTO txn_splits({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", tuple(row[c] for c in cols))
                if replaced.get("category"):
                    self.hub.execute("UPDATE txn_overrides SET category=? WHERE transaction_id=? AND category IS NULL", (replaced["category"], tid))
                self.hub.execute("UPDATE receipt_links SET state='rejected', category=NULL, updated_at=? WHERE receipt_id=? AND transaction_id=?", (stamp, rid, tid))
                rmatch.settle(self.hub, rid, rmatch.NOTHING, stamp)
        else:
            if r["status"] != "duplicate" or not r["duplicate_of"]:
                raise ApiError(409, "this receipt is not a duplicate")
            prow = self.hub.execute("SELECT * FROM receipts WHERE id=?", (r["duplicate_of"],)).fetchone()
            if not prow or not engine.receipt_counts(dict(prow)):
                raise ApiError(409, "the receipt it duplicates no longer counts")
            prim = dict(prow)
            if prim["total_cents"] != r["total_cents"]:
                raise ApiError(409, "the two receipts' totals differ")
            pid = prim["id"]
            others = [x[0] for x in self.hub.execute("SELECT id FROM receipts WHERE duplicate_of=? AND id NOT IN (?, ?)", (pid, rid, pid))]
            plive = [x for x in hubdb.rows(self.hub, "SELECT * FROM receipt_links WHERE receipt_id=?", (pid,)) if x["state"] == "linked"]
            touch += [("receipts", pid), ("receipt_links", pid), ("receipt_aliases", pid), ("receipt_aliases", rid)] \
                + [("receipts", o) for o in others] + [("txn_splits", x["transaction_id"]) for x in plive]
            payload["primary_was"] = pid

            def apply():
                stamp = hubdb.now()
                pchk, rchk = _loads(prim["checks"]) or {}, _loads(r["checks"]) or {}
                moved = pchk.pop("match", None)
                if moved is not None:
                    rchk["match"] = moved
                self.hub.execute("UPDATE receipts SET status=?, duplicate_of=NULL, checks=?, updated_at=? WHERE id=?", (prim["status"], json.dumps(rchk), stamp, rid))
                self.hub.execute("UPDATE receipts SET status='duplicate', duplicate_of=?, checks=?, updated_at=? WHERE id=?", (rid, json.dumps(pchk), stamp, pid))
                for o in others:
                    self.hub.execute("UPDATE receipts SET duplicate_of=?, updated_at=? WHERE id=?", (rid, stamp, o))
                self.hub.execute("DELETE FROM receipt_links WHERE receipt_id=?", (rid,))
                self.hub.execute("UPDATE receipt_links SET receipt_id=? WHERE receipt_id=?", (rid, pid))
                self.hub.execute("UPDATE txn_splits SET receipt_id=? WHERE receipt_id=? AND source='receipt'", (rid, pid))
                self.hub.execute("UPDATE receipt_aliases SET receipt_id=? WHERE receipt_id=?", (rid, pid))
                rcat.allocate_receipt(self.hub, rid)
                rcat.recategorize(self.hub, tax, rcat.defaults_from_txns(d0["txns"]), [rid])
                now_r = dict(self.hub.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone())
                for x in plive:
                    t = bank.get(x["transaction_id"])
                    w = rmatch.want_linked(self.hub, now_r, t, tax, rmatch.match_info(now_r)) if t and not (moved or {}).get("kept") else None
                    if w is not None:
                        rmatch.settle(self.hub, rid, w, stamp)

        if check_key:
            touch.append(("check_marks", check_key))
            payload["check_impact_cents"] = open_items[check_key]["impact_cents"]
        else:
            touch.append(("check_marks", own))
        self.hub.execute("BEGIN IMMEDIATE")
        try:
            entries = self._snap(touch)
            apply()
            if check_key:
                self.hub.execute("INSERT INTO check_marks(key, action, updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET action=excluded.action, updated_at=excluded.updated_at",
                                 (check_key, action, hubdb.now()))
            self._bump()
            d1 = self.data()
            imp = _impact(d0, d1)
            payload.update({"safe_delta_cents": imp["safe_delta_cents"], "spend_delta_cents": imp["spend_delta_cents"], "months": imp["months"],
                            "after": self._snap([(e["table"], e["key"]) for e in entries])})
            summary = _receipt_summary(action, payload, imp, self.hub, rid, tax)
            fid = self.hub.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, check_key, before, applied_txns, applied_cents, summary) "
                                   "VALUES(?,?,?,?,?,?,?,?,?,?)",
                                   (hubdb.now(), "receipt", f"{rid}:{tid}" if tid else str(rid), action, json.dumps(payload), check_key,
                                    json.dumps({"entries": entries}), imp["transactions"], imp["cents"], summary)).lastrowid
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            raise
        finally:
            self._bump()
        checks = self.checks()
        return {"id": fid, "target": "receipt", "action": action, "summary": summary, "check_key": check_key,
                "applied": {"transactions": imp["transactions"], "cents": imp["cents"], "months": imp["months"]},
                "safe_delta_cents": imp["safe_delta_cents"], "spend_delta_cents": imp["spend_delta_cents"], "undo": True,
                "remaining_checks": checks["count"], "progress": checks["progress"]}

    def undo_feedback(self, fid: int) -> dict:
        row = self.hub.execute("SELECT * FROM feedback WHERE id=?", (fid,)).fetchone()
        if not row:
            raise ApiError(404, "no such change")
        if row["undone_at"]:
            raise ApiError(409, "already undone")
        entries = json.loads(row["before"])["entries"]
        if any(e["table"] not in SNAP_KEYS for e in entries):
            raise ApiError(409, "this change was made by a newer version of the app and can't be undone by this one")
        keys = {(e["table"], str(e["key"])) for e in entries}
        rules = [dict(r) for e in entries if e["table"] == "item_rules"
                 for r in [self.hub.execute("SELECT * FROM item_rules WHERE id=?", (e["key"],)).fetchone()] if r]
        later_receipts = set()
        snap_filed = set()
        for later in hubdb.rows(self.hub, "SELECT before FROM feedback WHERE id>? AND undone_at IS NULL", (fid,)):
            ents = json.loads(later["before"])["entries"]
            if keys & {(e["table"], str(e["key"])) for e in ents}:
                raise ApiError(409, "undo the later change first")
            later_receipts |= {str(e["key"]) for e in ents if e["table"] == "receipt_items"}
            for e in ents if rules else ():
                if e["table"] == "receipt_items" and e["rows"]:
                    store = (self.hub.execute("SELECT store FROM receipts WHERE id=?", (e["key"],)).fetchone() or [None])[0]
                    if any(it["cat_source"] == r["scope"] and rcat.rule_matches(r, it, store) for it in e["rows"] for r in rules):
                        snap_filed.add(str(e["key"]))
        after = (_loads(row["payload"]) or {}).get("after")
        if after is not None and not _same_rows(after, self._snap([(e["table"], e["key"]) for e in after])):
            raise ApiError(409, "it was changed again since; undo the later change first")
        d0 = self.data()
        self.hub.execute("BEGIN IMMEDIATE")
        try:
            self._restore(entries)
            if rules:
                plan = rcat.plan(self.hub, hubdb.load_taxonomy(self.hub), rcat.defaults_from_txns(d0["txns"]),
                                 exclude={int(e["key"]) for e in entries if e["table"] == "receipt_items"})
                refile = rcat.filed_by(self.hub, plan, rules)
                held = {str(k) for k in refile if str(k) in later_receipts} | snap_filed
                if held:
                    raise ApiError(409, f"a later change on {len(held)} receipt{'s' if len(held) != 1 else ''} this rule filed "
                                        "is still in place; undo that change first")
                rcat.write(self.hub, refile)
            self.hub.execute("UPDATE feedback SET undone_at=? WHERE id=?", (hubdb.now(), fid))
            self.hub.execute("COMMIT")
        except BaseException:
            self.hub.execute("ROLLBACK")
            raise
        finally:
            self._bump()
        d1 = self.data()
        checks = self.checks()
        return {"id": fid, "undone": True, "summary": f"Undone: {row['summary']}", "safe_delta_cents": _safe_delta(d0, d1),
                "remaining_checks": checks["count"], "progress": checks["progress"]}

    def feedback_list(self, q: dict) -> dict:
        limit = min(100, max(1, _qint(q, "limit", 20)))
        items = []
        for r in hubdb.rows(self.hub, "SELECT id, created_at, target, target_id, action, payload, summary, undone_at, applied_txns, applied_cents "
                                      "FROM feedback ORDER BY id DESC LIMIT ?", (limit,)):
            p = _loads(r.pop("payload")) or {}
            items.append({**r, "label": p.get("label"), "category": p.get("category"), "scope": p.get("scope")})
        return {"items": items}

    def sync_status(self) -> dict:
        st = syncer.state(self.hub)
        st["bank"] = self.money.sync_status()
        return st

    def sync_request(self) -> dict:
        res = syncer.request(self.hub, self.cfg.data_dir, self.cfg.bank_source or syncer.source_name(self.hub))
        self._bump()
        return res

    def plugin_route(self, name: str, query: dict) -> dict:
        handler = self.plugins.routes.get(name)
        if handler is None:
            raise ApiError(404, "no such plugin route")
        try:
            out = handler(pluginmod.View(self), dict(query))
        except Exception as e:
            raise ApiError(502, f"plugin route failed ({type(e).__name__})") from None
        return out if isinstance(out, dict) else {"result": out}

    def connections(self) -> dict:
        self._fresh_money()
        items = [it for it in self.money.items()]
        link = conns.session(self.hub, self.cfg.data_dir)
        syncing = link.get("state") == "syncing" or syncer.state(self.hub).get("state") == "syncing"
        env = items[0]["env"] if items else None
        return {"env": env, "institutions": conns.institutions(items, self.money.accounts(), syncing), "link": link,
                "cost": conns.current_cost(self.hub, items),
                "helper": conns.helper(self.hub, self.cfg.data_dir, self.cfg.link_helper)}

    def _link(self, fn, *args) -> dict:
        try:
            out = fn(self.hub, self.cfg.data_dir, *args)
        except conns.LinkError as e:
            raise ApiError(e.status, e.message, {"link": e.link} if e.link else None)
        self._bump()
        return out

    def link_request(self, body: dict) -> dict:
        return self._link(conns.request, self.money.items(), body, self.cfg.link_helper)

    def connection_setup(self, body: dict) -> dict:
        return self._link(conns.setup, body, self.cfg.link_helper)

    def bank_key_saved(self, body: dict) -> dict:
        return self._link(conns.bank_key_saved, body, self.cfg.link_helper)

    def save_plan(self, body: dict) -> dict:
        try:
            out = conns.save_plan(self.hub, self.money.items(), body)
        except conns.LinkError as e:
            raise ApiError(e.status, e.message)
        self._bump()
        return out

    def link_result(self, rid: str, body: dict) -> dict:
        return self._link(conns.result, rid, body)

    def link_exit(self, rid: str, body: dict) -> dict:
        return self._link(conns.exit_, rid, body)

    def reconcile(self) -> dict:
        d = self.data()
        return d["reconcile"]

    def accounts(self) -> dict:
        d = self.data()
        as_of, txns = d["as_of"], d["txns"]
        out = []
        for a in d["accounts"]:
            own = [t for t in txns if t["account_id"] == a["account_id"]]
            hist = [] if a.get("currency_excluded") else engine.daily_balances(a.get("current_cents") or 0, own, as_of, 90, credit=a["type"] == "credit" or "owed_unsigned" in a)
            out.append({**a, "history": [{"date": h[0], "cents": h[1]} for h in hist], "txn_count": len(own)})
        return {"accounts": out, "same_accounts": conns.same_accounts(d["accounts"], self.money.items()), "utilization": engine.utilization(d["accounts"]),
                "net_worth": engine.net_worth(d["accounts"]), "net_worth_history": self._net_worth_history(d["accounts"], txns, as_of, 90),
                "manual_assets": [], "manual_debts": [],
                "manual_history": [], "valuation_snapshots": [], "reconcile": {"ok": d["reconcile"]["ok"]}}

    def account(self, aid: str) -> dict:
        d = self.data()
        a = next((x for x in d["accounts"] if x["account_id"] == aid), None)
        if not a:
            raise ApiError(404, "no such account")
        own = [t for t in d["txns"] if t["account_id"] == aid]
        hist = [] if a.get("currency_excluded") else engine.daily_balances(a.get("current_cents") or 0, own, d["as_of"], 365, credit=a["type"] == "credit" or "owed_unsigned" in a)
        names = {x["account_id"]: x["name"] for x in d["accounts"]}
        months = engine.month_range(own, d["as_of"])[-24:]
        return {**a, "history": [{"date": h[0], "cents": h[1]} for h in hist],
                "monthly": engine.monthly_series([t for t in own if engine.is_spend(t)], months),
                "transactions": [_txn_view(t, names, d["tax"]) for t in own[:300]], "txn_count": len(own),
                "recent": [_txn_view(t, names, d["tax"]) for t in own[:20]]}

    def goals(self) -> list[dict]:
        d = self.data()
        balances = {a["account_id"]: a.get("current_cents") or 0 for a in d["accounts"] if a["type"] == "depository"}
        out = []
        for g in hubdb.rows(self.hub, "SELECT * FROM goals ORDER BY done_at IS NOT NULL, id"):
            saved = balances.get(g["account_id"], g["saved_cents"]) if g["account_id"] else g["saved_cents"]
            g["current_cents"] = saved
            g["pct"] = min(100, round(100 * saved / g["target_cents"], 1)) if g["target_cents"] else 0
            out.append(g)
        if not any(g["kind"] == "emergency" for g in out):
            out.insert(0, self._emergency_suggestion(d))
        return out

    def _emergency_suggestion(self, d) -> dict:
        ts = d["ts"]
        ess = sum((ts["nodes"][b]["typical_cents"] or 0) for b in d["tax"].buckets() if d["tax"].role(b) in ("fixed", "essential", "debt"))
        savings = [a for a in d["accounts"] if a["type"] == "depository" and (a.get("subtype") or "") == "savings"]
        # The largest, not the first by name: that one may be closed.
        savings.sort(key=lambda a: (a.get("current_cents") is None, -(a.get("current_cents") or 0)))
        cur = savings[0].get("current_cents") or 0 if savings else 0
        return {"id": None, "name": "Emergency fund", "kind": "emergency", "target_cents": ess, "suggested": True,
                "account_id": savings[0]["account_id"] if savings else None, "current_cents": cur,
                "pct": min(100, round(100 * cur / ess, 1)) if ess else 0,
                "note": "One typical month of fixed bills, essentials and debt payments (median of recent full months)."}

    def add_goal(self, body: dict) -> dict:
        name = (_str(body, "name") or "").strip()[:60]
        if not name:
            raise ApiError(400, "name required")
        target = _int(body, "target_cents", required=True)
        if target <= 0:
            raise ApiError(400, "target must be positive")
        kind = "emergency" if _str(body, "kind") == "emergency" else "custom"
        cur = self.hub.execute("INSERT INTO goals(name, kind, target_cents, account_id, saved_cents, created_at) VALUES(?,?,?,?,?,?)",
                               (name, kind, target, _str(body, "account_id") or None, _int(body, "saved_cents") or 0, hubdb.now()))
        self._bump()
        return next(g for g in self.goals() if g["id"] == cur.lastrowid)

    def patch_goal(self, gid: int, body: dict) -> dict:
        cur = self.hub.execute("SELECT * FROM goals WHERE id=?", (gid,)).fetchone()
        if not cur:
            raise ApiError(404, "no such goal")
        row = dict(cur)
        for k in ("name", "account_id"):
            if k in body:
                row[k] = _str(body, k)
        for k in ("target_cents", "saved_cents"):
            if k in body:
                row[k] = _int(body, k)
        if not (row["name"] or "").strip():
            raise ApiError(400, "name required")
        if not row["target_cents"] or row["target_cents"] <= 0:
            raise ApiError(400, "target must be positive")
        if "done" in body:
            row["done_at"] = _today().isoformat() if body["done"] else None
        self.hub.execute("UPDATE goals SET name=?, target_cents=?, account_id=?, saved_cents=?, done_at=? WHERE id=?",
                         (row["name"], int(row["target_cents"]), row["account_id"] or None, int(row["saved_cents"] or 0), row["done_at"], gid))
        self._bump()
        return next(g for g in self.goals() if g["id"] == gid)

    def delete_goal(self, gid: int) -> dict:
        n = self.hub.execute("DELETE FROM goals WHERE id=?", (gid,)).rowcount
        if not n:
            raise ApiError(404, "no such goal")
        self._bump()
        return {"deleted": gid}

    def insights(self) -> list[dict]:
        d = self.data()
        return engine.insights(d["txns"], d["recurring"], d["accounts"], d["as_of"], d["tax"], d["ts"], d["safe"], self._counted_subs(d))

    def push_status(self) -> dict:
        return notify.status(self.hub, self.cfg.data_dir)

    def push_subscribe(self, body: dict) -> dict:
        pub = notify.public_key(self.cfg.data_dir)
        if not pub:
            raise ApiError(409, "push is not set up on the server yet")
        sub = body.get("subscription")
        if not isinstance(sub, dict) or not isinstance(sub.get("keys"), dict):
            raise ApiError(400, "subscription required")
        endpoint = _str(sub, "endpoint", 1024) or ""
        try:
            webpush.check_endpoint(endpoint)
        except webpush.EndpointRefused as e:
            raise ApiError(400, f"endpoint refused: {e}")
        p256dh, auth = _str(sub["keys"], "p256dh", 200), _str(sub["keys"], "auth", 100)
        if not webpush.valid_public_key(p256dh) or not webpush.valid_auth(auth):
            raise ApiError(400, "bad subscription keys")
        self.hub.execute("INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, device, created_at) VALUES(?,?,?,?,?,?) "
                         "ON CONFLICT(endpoint) DO UPDATE SET p256dh=excluded.p256dh, auth=excluded.auth, vapid_pub=excluded.vapid_pub, "
                         "device=excluded.device, failures=0",
                         (endpoint, p256dh, auth, pub, (_str(body, "device", 40) or "").strip() or None, hubdb.now()))
        n = self.hub.execute("SELECT count(*) FROM push_subscriptions").fetchone()[0]
        if n > notify.MAX_SUBSCRIPTIONS:
            self.hub.execute("DELETE FROM push_subscriptions WHERE id IN (SELECT id FROM push_subscriptions ORDER BY id LIMIT ?)", (n - notify.MAX_SUBSCRIPTIONS,))
        return self.push_status()

    def push_unsubscribe(self, body: dict) -> dict:
        endpoint = _str(body, "endpoint", 1024)
        if not endpoint:
            raise ApiError(400, "endpoint required")
        self.hub.execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))
        return self.push_status()

    def set_push_prefs(self, body: dict) -> dict:
        try:
            notify.set_prefs(self.hub, body)
        except ValueError as e:
            raise ApiError(400, str(e))
        return self.push_status()

    def push_test(self) -> dict:
        if not self.hub.execute("SELECT 1 FROM push_subscriptions LIMIT 1").fetchone():
            raise ApiError(409, "no device has notifications on")
        last = hubdb.get_setting(self.hub, "push.test_at")
        now = datetime.now(timezone.utc)
        if last and now - datetime.fromisoformat(last) < notify.TEST_COOLDOWN:
            raise ApiError(409, "a test was just requested; wait a minute")
        hubdb.set_setting(self.hub, "push.test_at", now.replace(microsecond=0).isoformat())
        (self.cfg.data_dir / notify.MARKER).write_text(now.isoformat() + "\n")
        return {**self.push_status(), "test": "requested"}

    def receipt_token(self, raw: str) -> dict | None:
        want = hashlib.sha256(raw.encode()).hexdigest()
        with self.lock:
            found = None
            for row in hubdb.rows(self.hub, "SELECT id, token_hash, revoked_at FROM device_tokens"):
                if hmac.compare_digest(row["token_hash"], want):
                    found = row
            return found

    def _receipt_quota(self, token_id: int | None, consume: bool) -> None:
        today = _today().isoformat()
        if token_id is not None:
            row = self.hub.execute("SELECT uses_today, day, revoked_at FROM device_tokens WHERE id=?", (token_id,)).fetchone()
            if not row or row["revoked_at"]:
                raise ApiError(401, "this upload token was revoked")
            used = row["uses_today"] if row["day"] == today else 0
            if used >= RECEIPT_TOKEN_DAY_LIMIT:
                raise ApiError(429, f"this device has sent {RECEIPT_TOKEN_DAY_LIMIT} receipts today; try again tomorrow")
            if consume:
                self.hub.execute("UPDATE device_tokens SET uses_today=?, day=?, last_used_at=? WHERE id=?", (used + 1, today, hubdb.now(), token_id))
            return
        st = self._setting_json("receipts.cookie_uploads") or {}
        used = st.get("n", 0) if st.get("day") == today else 0
        if used >= RECEIPT_COOKIE_DAY_LIMIT:
            raise ApiError(429, f"{RECEIPT_COOKIE_DAY_LIMIT} receipts today already; try again tomorrow")
        if consume:
            hubdb.set_setting(self.hub, "receipts.cookie_uploads", json.dumps({"day": today, "n": used + 1}))

    def receipt_upload_allowed(self, token_id: int | None) -> None:
        with self.lock:
            self._receipt_quota(token_id, consume=False)

    def receipt_upload(self, tmp_name: str, mime: str, size: int, raw_sha: str, token_id: int | None, session: str | None) -> dict:
        with self.lock:
            final = None
            self.hub.execute("BEGIN IMMEDIATE")
            try:
                self._receipt_quota(token_id, consume=True)
                stamp = hubdb.now()
                source = "token" if token_id is not None else "camera"
                rid, seq = None, 1
                if session:
                    row = self.hub.execute("SELECT r.id, max(f.seq) AS seq, max(f.created_at) AS last FROM receipts r JOIN receipt_files f ON f.receipt_id=r.id "
                                           "WHERE r.session_id=? AND r.source=? AND r.status='received' GROUP BY r.id ORDER BY r.id DESC LIMIT 1",
                                           (session, source)).fetchone()
                    if row and (datetime.fromisoformat(stamp) - datetime.fromisoformat(row["last"])).total_seconds() <= RECEIPT_SESSION_S:
                        if row["seq"] >= RECEIPT_MAX_SHOTS:
                            raise ApiError(409, f"one receipt takes at most {RECEIPT_MAX_SHOTS} photos")
                        rid, seq = row["id"], row["seq"] + 1
                if rid is None:
                    rid = rstore.add_receipt(self.hub, source=source, status="received", session_id=session, stamp=stamp)
                final = rupload.finalize(self.cfg.data_dir, tmp_name, mime)
                self.hub.execute("INSERT INTO receipt_files(receipt_id, seq, inbox_name, raw_sha256, mime, bytes, created_at) VALUES(?,?,?,?,?,?,?)",
                                 (rid, seq, final, raw_sha, mime, size, stamp))
                self.hub.execute("UPDATE receipts SET updated_at=? WHERE id=?", (stamp, rid))
                self.hub.execute("COMMIT")
            except BaseException:
                self.hub.execute("ROLLBACK")
                rupload.discard(self.cfg.data_dir, final)
                (rstore.inbox_dir(self.cfg.data_dir) / tmp_name).unlink(missing_ok=True)
                raise
            finally:
                self._bump()
            fd = os.open(self.cfg.data_dir / rstore.MARKER, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                fh.write(stamp + "\n")
            return {"id": rid, "status": "received", "photos": seq}

    def mint_receipt_token(self, body: dict) -> dict:
        label = (_str(body, "label", 40) or "").strip()
        if not label:
            raise ApiError(400, "label required")
        if self.hub.execute("SELECT count(*) FROM device_tokens WHERE revoked_at IS NULL").fetchone()[0] >= RECEIPT_MAX_TOKENS:
            raise ApiError(409, f"at most {RECEIPT_MAX_TOKENS} live upload tokens; revoke one first")
        raw = "mhr_" + secrets.token_urlsafe(32)
        stamp = hubdb.now()
        tid = self.hub.execute("INSERT INTO device_tokens(label, token_hash, created_at) VALUES(?,?,?)",
                               (label, hashlib.sha256(raw.encode()).hexdigest(), stamp)).lastrowid
        return {"id": tid, "label": label, "token": raw, "created_at": stamp, "shown_once": True}

    def receipt_tokens(self) -> dict:
        today = _today().isoformat()
        items = [{"id": r["id"], "label": r["label"], "created_at": r["created_at"], "last_used_at": r["last_used_at"], "revoked_at": r["revoked_at"],
                  "uses_today": r["uses_today"] if r["day"] == today else 0, "limit_per_day": RECEIPT_TOKEN_DAY_LIMIT}
                 for r in hubdb.rows(self.hub, "SELECT id, label, created_at, last_used_at, revoked_at, uses_today, day FROM device_tokens ORDER BY id")]
        return {"items": items}

    def revoke_receipt_token(self, tid: int) -> dict:
        row = self.hub.execute("SELECT id, revoked_at FROM device_tokens WHERE id=?", (tid,)).fetchone()
        if not row:
            raise ApiError(404, "no such token")
        stamp = row["revoked_at"] or hubdb.now()
        self.hub.execute("UPDATE device_tokens SET revoked_at=? WHERE id=?", (stamp, tid))
        return {"id": tid, "revoked_at": stamp}

    def receipts(self, q: dict) -> dict:
        limit = min(200, max(1, _qint(q, "limit", 50)))
        before = _qint(q, "before", 0)
        out = hubdb.rows(self.hub, "SELECT r.id, r.status, r.source, r.store, r.purchased_at, r.total_cents, r.created_at, r.updated_at, r.duplicate_of, "
                                   "coalesce(r.item_count, (SELECT count(*) FROM receipt_items i WHERE i.receipt_id=r.id)) AS item_count, "
                                   "(SELECT count(*) FROM receipt_files f WHERE f.receipt_id=r.id) AS photos "
                                   "FROM receipts r WHERE r.status != 'deleted' AND (? <= 0 OR r.id < ?) ORDER BY r.id DESC LIMIT ?",
                          (before, before, limit + 1))
        more, out = len(out) > limit, out[:limit]
        rank = {"linked": 3, "pending_hint": 2, "asked": 1}
        best: dict[int, str] = {}
        for ln in hubdb.rows(self.hub, "SELECT receipt_id, state FROM receipt_links WHERE state != 'rejected'"):
            if rank.get(ln["state"], 0) > rank.get(best.get(ln["receipt_id"]), 0):
                best[ln["receipt_id"]] = ln["state"]
        for r in out:
            r["link_state"] = best.get(r["id"])
        # Totals over every receipt, not only the rows on this page.
        to_check = self.hub.execute("SELECT count(*) FROM receipts WHERE status IN ('asked','needs_look')").fetchone()[0]
        marks = ",".join("?" * len(rmatch.COUNTING))
        months = {r["month"]: {"count": r["n"], "cents": r["cents"]} for r in hubdb.rows(
            self.hub, "SELECT substr(purchased_at,1,7) AS month, count(*) AS n, coalesce(sum(total_cents),0) AS cents "
                      f"FROM receipts WHERE coalesce(purchased_at,'')!='' AND status IN ({marks}) GROUP BY 1 ORDER BY 1 DESC", rmatch.COUNTING)}
        return {"items": out, "count": len(out), "next_before": out[-1]["id"] if more else None, "to_check": to_check, "months": months}

    def receipt(self, rid: int) -> dict:
        row = self.hub.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
        if not row:
            raise ApiError(404, "no such receipt")
        r = dict(row)
        r.pop("identity_key", None)
        r["checks"] = _loads(r.get("checks"))
        r["files"] = [{"seq": f["seq"], "mime": f["mime"], "bytes": f["bytes"], "created_at": f["created_at"],
                       "photo": bool(f["sha256"] and f["stripped_at"]) and r["status"] != "deleted"}
                      for f in hubdb.rows(self.hub, "SELECT seq, mime, bytes, created_at, sha256, stripped_at FROM receipt_files WHERE receipt_id=? ORDER BY seq", (rid,))]
        r["items"] = hubdb.rows(self.hub, "SELECT line, raw_text, description, upc, qty, unit_cents, line_cents, discount_cents, tax_cents, flag, taxed, "
                                          "category, cat_source, confidence FROM receipt_items WHERE receipt_id=? ORDER BY line", (rid,))
        r["links"] = hubdb.rows(self.hub, "SELECT transaction_id, state, category, created_at, updated_at FROM receipt_links WHERE receipt_id=? ORDER BY created_at", (rid,))
        r["match"] = r["charge"] = None
        if r["status"] != "deleted":
            d = self.data()
            card = next((c for c in self._match_checks(d) if c["receipt_id"] == rid), None)
            if card:
                mark = self.hub.execute("SELECT action FROM check_marks WHERE key=?", (card["key"],)).fetchone()
                card["later"] = bool(mark and mark["action"] == "later")
            r["match"] = card
            live = next((x for x in r["links"] if x["state"] in rmatch.LIVE), None)
            if live:
                r["charge"] = self._receipt_charge(d, live["transaction_id"], live["state"], dict(row))
        return r

    def _receipt_charge(self, d: dict, tid: str, state: str, row: dict) -> dict:
        tax = d["tax"]
        parts = [x for x in d["txns"] if x.get("split_of") == tid]
        t = next((x for x in d["txns"] if x["transaction_id"] == tid), None) or (parts[0] if parts else None)
        out = {"transaction_id": tid, "state": state, "found": t is not None}
        if t is None:
            return out
        names = {a["account_id"]: a["name"] for a in d["accounts"]}
        out.update({"merchant": t["merchant"], "merchant_key": t["merchant_key"], "date": t["date"], "pending": bool(t["pending"]),
                    "account": names.get(t["account_id"]), "amount_cents": d["bank_amounts"].get(tid, t["amount_cents"]),
                    "category": None if parts else t["category"], "path": None if parts else tax.path(t["category"]),
                    "category_source": None if parts else t.get("category_source"),
                    "split_by": (("receipt" if any(p.get("receipt_id") for p in parts) else "user") if parts else None),
                    "kept": bool((rmatch.match_info(row) or {}).get("kept")),
                    "parts": [{"category": p["category"], "path": tax.path(p["category"]), "amount_cents": p["amount_cents"]} for p in parts]})
        return out

    def receipt_photo(self, rid: int, q: dict) -> tuple:
        seq = _qint(q, "seq", 1)
        row = self.hub.execute("SELECT f.sha256, f.stripped_at, r.status FROM receipt_files f JOIN receipts r ON r.id=f.receipt_id "
                               "WHERE f.receipt_id=? AND f.seq=?", (rid, seq)).fetchone()
        sha = row["sha256"] if row else None
        if not row or row["status"] == "deleted" or not row["stripped_at"] or not sha or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ApiError(404, "no photo yet")
        p = rstore.photos_dir(self.cfg.data_dir) / f"{sha}.jpg"
        if not p.is_file():
            raise ApiError(404, "no photo yet")
        return "image/jpeg", p.read_bytes()

    def delete_receipt(self, rid: int) -> dict:
        row = self.hub.execute("SELECT id, status FROM receipts WHERE id=?", (rid,)).fetchone()
        if not row:
            raise ApiError(404, "no such receipt")
        if self.hub.execute("SELECT 1 FROM receipt_links WHERE receipt_id=? AND state='linked'", (rid,)).fetchone():
            raise ApiError(409, "undo the receipt's match first")
        stamp = hubdb.now()
        if row["status"] != "deleted":
            self.hub.execute("UPDATE receipts SET status='deleted', deleted_at=?, updated_at=? WHERE id=?", (stamp, stamp, rid))
            self._bump()
        removed = 0
        for f in hubdb.rows(self.hub, "SELECT inbox_name, sha256 FROM receipt_files WHERE receipt_id=?", (rid,)):
            raw = rstore.inbox_dir(self.cfg.data_dir) / f["inbox_name"] if f["inbox_name"] and "/" not in f["inbox_name"] else None
            if raw and raw.is_file():
                raw.unlink()
                removed += 1
            sha = f["sha256"]
            if sha and re.fullmatch(r"[0-9a-f]{64}", sha) and not self.hub.execute(
                    "SELECT 1 FROM receipt_files f JOIN receipts r ON r.id=f.receipt_id WHERE f.sha256=? AND r.status != 'deleted'", (sha,)).fetchone():
                p = rstore.photos_dir(self.cfg.data_dir) / f"{sha}.jpg"
                if p.is_file():
                    p.unlink()
                    removed += 1
        return {"id": rid, "status": "deleted", "files_removed": removed}

    def _receipts_route(self, m: str, path: str, query: dict, body: dict) -> tuple[int, object]:
        if path == "/api/receipts" and m == "GET":
            return 200, self.receipts(query)
        if path == "/api/receipts/tokens":
            if m == "GET":
                return 200, self.receipt_tokens()
            if m == "POST":
                return 201, self.mint_receipt_token(body)
        r = re.fullmatch(r"/api/receipts/tokens/(\d{1,12})/revoke", path)
        if r and m == "POST":
            return 200, self.revoke_receipt_token(int(r.group(1)))
        r = re.fullmatch(r"/api/receipts/(\d{1,12})", path)
        if r and m == "GET":
            return 200, self.receipt(int(r.group(1)))
        r = re.fullmatch(r"/api/receipts/(\d{1,12})/photo", path)
        if r and m == "GET":
            return 200, self.receipt_photo(int(r.group(1)), query)
        r = re.fullmatch(r"/api/receipts/(\d{1,12})/delete", path)
        if r and m == "POST":
            return 200, self.delete_receipt(int(r.group(1)))
        return 404, {"error": "not found"}

    def agent_tokens_list(self) -> dict:
        return {"tokens": [_agent_token_view(t) for t in agent_tokens.list(self.hub)]}

    def agent_token_issue(self, body: dict) -> dict:
        label = (_str(body, "label", agent_tokens.LABEL_MAX + 1) or "").strip()
        if not label:
            raise ApiError(400, "label required")
        grant = _agent_grant(body.get("scopes"))
        ttl = _agent_ttl(body)
        try:
            made = agent_tokens.issue(self.hub, label, grant, ttl)
        except (PermissionError, ValueError) as exc:
            raise ApiError(400, str(exc)) from None
        out = _agent_token_view(made)
        out["token"] = made["token"]
        out["shown_once"] = True
        return out

    def agent_token_revoke(self, token_id: int) -> dict:
        try:
            return agent_tokens.revoke(self.hub, token_id)
        except KeyError:
            raise ApiError(404, "no such token") from None

    def agent_audit_page(self, query: dict) -> dict:
        limit = _qint(query, "limit", 50)
        if not 1 <= limit <= 200:
            raise ApiError(400, "limit must be between 1 and 200")
        before = _qint(query, "before", 0) if query.get("before") not in (None, "") else None
        if before is not None and before < 1:
            raise ApiError(400, "before must be a positive id")
        try:
            page = agent_audit.entries(self.hub, limit, before)
        except ValueError as exc:
            raise ApiError(400, str(exc)) from None
        page["verify_chain"] = agent_audit.verify_chain(self.hub)
        return page

    def handle(self, method: str, path: str, query: dict, body: dict | None, key: str | None = None) -> tuple[int, object]:
        with self.lock:
            if key and method.upper() == "POST" and not path.startswith(("/api/receipts", "/api/agents/", "/api/connections/")):
                return self._once(key, path, query, body)
            return self._handle(method, path, query, body)

    def _once(self, key: str, path: str, query: dict, body: dict | None) -> tuple[int, object]:
        """A form sends one random key with every try of the same save. The first answer is kept in the same transaction as
        what was saved, so a second try gets that answer and adds nothing. A refused try keeps nothing."""
        name, asked = (hashlib.sha256(x.encode()).hexdigest() for x in (key, f"{path}\n{json.dumps(body)}"))
        self.hub.execute("BEGIN IMMEDIATE")
        self.hub.joined = True
        try:
            kept = _loads((hubdb.get_setting(self.hub, f"once:{name}") or "").partition("\n")[2])
            if kept:
                return (kept["status"], kept["answer"]) if kept["asked"] == asked else (422, {
                    "error": "Your first try was already saved, before this change. Close this and open it from the list to change it."})
            status, answer = self._handle("POST", path, query, body)
            if 200 <= status < 300:
                hubdb.set_setting(self.hub, f"once:{name}", f"{hubdb.now()}\n" + json.dumps({"asked": asked, "status": status, "answer": answer}))
                self.hub.execute(OLD)
                self.hub.execute("DELETE FROM settings WHERE key LIKE 'once:%' AND rowid NOT IN "
                                 "(SELECT rowid FROM settings WHERE key LIKE 'once:%' ORDER BY rowid DESC LIMIT ?)", (KEPT,))
                self.hub.joined = False
                self.hub.execute("COMMIT")
            return status, answer
        finally:
            self.hub.joined = False
            if self.hub.in_transaction:
                self.hub.execute("ROLLBACK")
            self._bump()

    def _handle(self, method: str, path: str, query: dict, body: dict | None) -> tuple[int, object]:
        body = body or {}
        m = method.upper()
        try:
            if path == "/api/receipts" or path.startswith("/api/receipts/"):
                if not self.cfg.receipts:
                    return 404, {"error": "not found"}
                return self._receipts_route(m, path, query, body)
            if path == "/api/agents/tokens":
                if m == "GET":
                    return 200, self.agent_tokens_list()
                if m == "POST":
                    return 201, self.agent_token_issue(body)
            r = re.fullmatch(r"/api/agents/tokens/(\d{1,12})/revoke", path)
            if r and m == "POST":
                return 200, self.agent_token_revoke(int(r.group(1)))
            if path == "/api/agents/audit" and m == "GET":
                return 200, self.agent_audit_page(query)
            if path == "/api/meta" and m == "GET":
                return 200, self.meta()
            if path == "/api/logos" and m == "GET":
                from . import logos
                return 200, {"logos": logos.index(self.cfg.data_dir)}
            if path == "/api/connections" and m == "GET":
                return 200, self.connections()
            if path == "/api/connections/link" and m == "POST":
                return 202, self.link_request(body)
            if path == "/api/connections/plan" and m == "POST":
                return 200, self.save_plan(body)
            if path == "/api/connections/setup" and m == "POST":
                return 202, self.connection_setup(body)
            if path == "/api/connections/setup" and m == "GET":
                try:
                    return 200, conns.setup_status(self.cfg.data_dir, query.get("id"))
                except conns.LinkError as e:
                    raise ApiError(e.status, e.message) from None
            if path == "/api/connections/bank-key" and m == "POST":
                return 200, self.bank_key_saved(body)
            if path == "/api/files/upload" and m == "GET":
                from .intake import uploads
                got = uploads.status(self.cfg.data_dir, query.get("id"))
                return (200, got) if got else (404, {"error": "no such upload"})
            r = re.fullmatch(r"/api/connections/link/([^/]+)/(result|exit)", path)
            if r and m == "POST":
                return 200, (self.link_result if r.group(2) == "result" else self.link_exit)(r.group(1), body)
            if path == "/api/home" and m == "GET":
                return 200, self.home(query)
            if path == "/api/transactions" and m == "GET":
                return 200, self.transactions(query)
            r = re.fullmatch(r"/api/transactions/([^/]+)", path)
            if r:
                if m == "GET":
                    return 200, self.transaction(r.group(1))
                if m == "PATCH":
                    return 200, self.patch_transaction(r.group(1), body)
            r = re.fullmatch(r"/api/merchants/(.+)", path)
            if r and m == "PATCH":
                return 200, self.patch_merchant(r.group(1), body)
            r = re.fullmatch(r"/api/merchant/(.+)", path)
            if r and m == "GET":
                return 200, self.merchant_page(r.group(1), query)
            r = re.fullmatch(r"/api/category/([^/]+)", path)
            if r and m == "GET":
                return 200, self.category_page(r.group(1), query)
            if path == "/api/spend" and m == "GET":
                return 200, self.spend(query)
            if path == "/api/category-bars" and m == "GET":
                return 200, self.category_bars(query)
            if path == "/api/periods" and m == "GET":
                return 200, self.periods(query)
            if path == "/api/folders" and m == "GET":
                return 200, self.folders_list(query)
            r = re.fullmatch(r"/api/folders/([^/]+)", path)
            if r and m == "GET":
                return 200, self.folder_page(r.group(1), query)
            if path == "/api/category-hints" and m == "GET":
                return 200, self.category_hints()
            if path == "/api/taxonomy":
                if m == "GET":
                    return 200, self.taxonomy()
                if m == "POST":
                    return 201, self.add_node(body)
            r = re.fullmatch(r"/api/taxonomy/([^/]+)", path)
            if r and m == "PATCH":
                return 200, self.patch_node(r.group(1), body)
            if path == "/api/rules":
                if m == "GET":
                    return 200, self.rules()
                if m == "POST":
                    return 201, self.add_rule(body)
            r = re.fullmatch(r"/api/rules/(\d+)", path)
            if r and m == "DELETE":
                return 200, self.delete_rule(int(r.group(1)))
            if path == "/api/plan":
                if m == "GET":
                    return 200, self.plan(query.get("month"))
                if m == "PUT":
                    return 200, self.set_budget(body)
            if path == "/api/plan/suggest" and m == "POST":
                return 200, self.adopt_suggestions()
            r = re.fullmatch(r"/api/plan/([a-z0-9_.]+)", path)
            if r and m == "DELETE":
                return 200, self.delete_budget(r.group(1), query.get("month"))
            if path == "/api/subscriptions" and m == "GET":
                return 200, self.subscriptions()
            if path == "/api/subscriptions/confirm" and m == "POST":
                return 200, self.confirm_subs(body)
            if path == "/api/trials" and m == "GET":
                return 200, self.trials()
            r = re.fullmatch(r"/api/trials/(\d{1,9})(/undo)?", path)
            if r and m == "POST":
                return 200, (self.trial_undo(int(r.group(1))) if r.group(2) else self.trial_action(int(r.group(1)), body))
            if path == "/api/entries":
                if m == "GET":
                    return 200, self.entries_list()
                if m == "POST":
                    return 201, self.add_entry(body)
            r = re.fullmatch(r"/api/entries/(\d{1,9})", path)
            if r and m == "PATCH":
                return 200, self.patch_entry(int(r.group(1)), body)
            if path == "/api/recurring" and m == "GET":
                return 200, self.recurring()
            r = re.fullmatch(r"/api/recurring/(.+)", path)
            if r and m == "PATCH":
                return 200, self.mark_recurring(r.group(1), body)
            if path == "/api/planner" and m == "GET":
                return 200, self.planner_view()
            if path == "/api/pay-picks" and m == "GET":
                return 200, self.pay_picks(query)
            if path == "/api/planner/carry" and m == "POST":
                return 200, self.set_planner_carry(body)
            if path == "/api/series-rules" and m == "POST":
                return 201, self.add_series_rule(body)
            r = re.fullmatch(r"/api/series-rules/(\d{1,12})/(undo|redo)", path)
            if r and m == "POST":
                return 200, (self.undo_series_rule if r.group(2) == "undo" else self.redo_series_rule)(int(r.group(1)))
            if path == "/api/pay-series" and m == "POST":
                return 201, self.add_pay_series(body)
            r = re.fullmatch(r"/api/pay-series/(\d{1,12})", path)
            if r and m == "PATCH":
                return 200, self.patch_pay_series(int(r.group(1)), body)
            if path == "/api/bills" and m == "POST":
                return 201, self.add_bill(body)
            r = re.fullmatch(r"/api/bills/(\d+)", path)
            if r:
                if m == "PATCH":
                    return 200, self.patch_bill(int(r.group(1)), body)
                if m == "DELETE":
                    return 200, self.delete_bill(int(r.group(1)))
            if path == "/api/checks" and m == "GET":
                return 200, self.checks()
            r = re.fullmatch(r"/api/checks/(.+)", path)
            if r and m == "POST":
                return 200, self.check_action(r.group(1), body)
            if path == "/api/feedback":
                if m == "GET":
                    return 200, self.feedback_list(query)
                if m == "POST":
                    return 201, self.feedback(body)
            r = re.fullmatch(r"/api/feedback/(\d{1,12})/undo", path)
            if r and m == "POST":
                return 200, self.undo_feedback(int(r.group(1)))
            if path == "/api/sync":
                if m == "GET":
                    return 200, self.sync_status()
                if m == "POST":
                    res = self.sync_request()
                    return (202 if res.get("accepted") else 409), res
            if path == "/api/reconcile" and m == "GET":
                return 200, self.reconcile()
            if path == "/api/accounts" and m == "GET":
                return 200, self.accounts()
            r = re.fullmatch(r"/api/accounts/([^/]+)", path)
            if r and m == "GET":
                return 200, self.account(r.group(1))
            if path == "/api/goals":
                if m == "GET":
                    return 200, self.goals()
                if m == "POST":
                    return 201, self.add_goal(body)
            r = re.fullmatch(r"/api/goals/(\d+)", path)
            if r:
                if m == "PATCH":
                    return 200, self.patch_goal(int(r.group(1)), body)
                if m == "DELETE":
                    return 200, self.delete_goal(int(r.group(1)))
            if path == "/api/push" and m == "GET":
                return 200, self.push_status()
            if path == "/api/push/subscribe" and m == "POST":
                return 200, self.push_subscribe(body)
            if path == "/api/push/unsubscribe" and m == "POST":
                return 200, self.push_unsubscribe(body)
            if path == "/api/push/prefs" and m == "PUT":
                return 200, self.set_push_prefs(body)
            if path == "/api/push/test" and m == "POST":
                return 202, self.push_test()
            if path == "/api/insights" and m == "GET":
                return 200, self.insights()
            if path == "/api/plugins" and m == "GET":
                return 200, self.plugins.describe()
            r = re.fullmatch(r"/api/plugins/([a-z][a-z0-9-]*)", path)
            if r and m == "GET":
                return 200, self.plugin_route(r.group(1), query)
            return 404, {"error": "not found"}
        except ApiError as e:
            return e.status, {"error": e.message, **e.extra}


def _upc_ok(upc) -> bool:
    from .receipts.parse import upc_ok
    return bool(upc) and upc_ok(upc)


def _line_total(it: dict) -> int:
    return int(it.get("line_cents") or 0) - int(it.get("discount_cents") or 0) + int(it.get("tax_cents") or 0)


def _store_label(store: str | None) -> str:
    if not store or store == "generic":
        return "the store"
    return " ".join(w[:1].upper() + w[1:].lower() for w in store.split())


def _item_changes(before: list[dict], after: list[dict]) -> tuple[int, int, int]:
    old = {(e["key"], r["line"]): r for e in before if e["table"] == "receipt_items" for r in e["rows"]}
    lines = cents = 0
    receipts = set()
    for e in after:
        if e["table"] != "receipt_items":
            continue
        for r in e["rows"]:
            o = old.get((e["key"], r["line"]))
            if o is None or (o["category"], o["cat_source"], o["confidence"]) != (r["category"], r["cat_source"], r["confidence"]):
                lines += 1
                cents += _line_total(r)
                receipts.add(e["key"])
    return lines, cents, len(receipts)


def _same_rows(stored: list[dict], now: list[dict]) -> bool:
    if len(stored) != len(now):
        return False
    for a, b in zip(stored, now):
        if (a["table"], str(a["key"])) != (b["table"], str(b["key"])) or len(a["rows"]) != len(b["rows"]):
            return False
        if any({k: rb.get(k) for k in ra} != ra for ra, rb in zip(a["rows"], b["rows"])):
            return False
    return True


def _receipt_summary(action: str, payload: dict, imp: dict, conn, rid: int, tax) -> str:
    n, cents = imp["transactions"], imp["cents"]
    charges = f"{n} charge{'s' if n != 1 else ''} ({engine._fmt(cents)})"
    if action == "link":
        r = conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()
        ln = conn.execute("SELECT category FROM receipt_links WHERE receipt_id=? AND state IN ('linked','pending_hint')", (rid,)).fetchone()
        parts = conn.execute("SELECT count(*) FROM txn_splits WHERE receipt_id=? AND source='receipt'", (rid,)).fetchone()[0]
        text = f"Matched to the {payload.get('merchant') or 'bank'} charge"
        if r and r["status"] == "pending_hint":
            text += "; waiting for it to post before splitting"
        elif parts:
            text += f"; split into {parts} parts"
        elif ln and ln["category"]:
            text += f"; filed as {tax.label(ln['category'])}"
        return text
    if action == "keep_mine":
        return "Kept yours; the receipt stays matched to this charge"
    if action == "none":
        k = payload.get("rejected") or 0
        return f"None of these: {k} charge{'s' if k != 1 else ''} won't be suggested again" if k else "Stopped looking for this receipt's charge"
    if action == "unlink":
        return "Not this charge: the receipt's match came off " + charges + ("; your own split is back" if payload.get("restored") else "")
    return "This photo is now the receipt that counts; the other one is its duplicate"


CAT_SORTS = {"new": lambda t: (_neg_date(t["date"]), t["transaction_id"]), "old": lambda t: (t["date"], t["transaction_id"]),
             "big": lambda t: (t["amount_cents"], t["date"]), "small": lambda t: (-t["amount_cents"], t["date"])}


def _neg_date(d: str) -> tuple:
    return tuple(-ord(ch) for ch in d)


FILTER_KEYS = ("q", "category", "account", "merchant", "pending", "uncategorized", "unconfirmed", "role", "from", "to", "folder")


def _txn_view(t: dict, names: dict, tax) -> dict:
    return {
        "id": t["transaction_id"], "account_id": t["account_id"],
        "account": names.get(t["account_id"]) or ("Your entries" if t["account_id"] == entriesmod.ENTRY_ACCOUNT else None),
        "entry": t["account_id"] == entriesmod.ENTRY_ACCOUNT,
        "date": t["date"], "amount_cents": t["amount_cents"], "merchant": t["merchant"], "merchant_key": t["merchant_key"],
        "category": t["category"], "category_label": tax.label(t["category"]), "path": tax.path(t["category"]), "role": t.get("role"),
        "category_source": t["category_source"], "confirmed": bool(t.get("confirmed")), "pending": bool(t["pending"]), "note": t.get("note"),
        "channel": t.get("payment_channel"), "spend": engine.is_spend(t), "split_of": t.get("split_of"),
    }


def _next_cents(r: dict, field: str = "typical_cents") -> int:
    return r["next_cents"] if r.get("next_cents") is not None else r[field]


def _proj_fields(r: dict) -> dict:
    return {"key": r.get("series_key"), "orig_date": r.get("next_orig_date") or r.get("next_expected"), "rules": r.get("rules") or [],
            "uncertain": r.get("uncertain") or [], "cadence": r.get("cadence")}


def _upcoming(rec: list[dict]) -> list[dict]:
    out = [r for r in rec if r["active"] and r["next_expected"] and r["kind"] != "income" and r.get("counted", True)]
    out.sort(key=lambda r: r["next_expected"])
    return out


def _loads(raw: str | None):
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _similar_names(txns: list[dict]) -> dict[str, dict[str, tuple]]:
    out: dict[str, dict[str, tuple]] = {}
    for t in txns:
        if not t.get("confirmed") or not engine.is_spend(t) or t.get("split_of"):
            continue
        first = (t["merchant_key"].split(" ") or [""])[0]
        if len(first) >= 4:
            out.setdefault(first, {})[t["merchant_key"]] = (t["category"], t["merchant"])
    return out


def _like(similar: dict, key: str) -> tuple | None:
    first = (key.split(" ") or [""])[0]
    others = {k: v for k, v in similar.get(first, {}).items() if k != key}
    if not others:
        return None
    counts: dict[str, list] = {}
    for cat, name in others.values():
        counts.setdefault(cat, []).append(name)
    cat = max(counts, key=lambda c: len(counts[c]))
    return cat, counts[cat][0]


def _txn_sig(d: dict) -> dict[str, tuple]:
    out: dict[str, list] = {}
    for t in d["txns"]:
        out.setdefault(t.get("split_of") or t["transaction_id"], []).append((t["category"], t["amount_cents"], bool(t.get("confirmed"))))
    return {k: tuple(v) for k, v in out.items()}


def _spend_all(d: dict) -> int:
    tax, bm = d["tax"], d["ts"]["by_month"]
    return sum(v for m in bm for n, v in bm[m].items() if tax.depth(n) == 0 and tax.role(n) in OUTFLOW_ROLES)


def _safe_delta(d0: dict, d1: dict) -> int | None:
    before, after = d0["safe"]["safe_cents"], d1["safe"]["safe_cents"]
    return None if before is None or after is None else after - before


def _impact(d0: dict, d1: dict, series_key: str | None = None) -> dict:
    s0, s1 = _txn_sig(d0), _txn_sig(d1)
    changed = {k for k in s0.keys() | s1.keys() if s0.get(k) != s1.get(k)}
    r0 = {r["series_key"]: (r["kind"], r.get("status"), r.get("counted")) for r in d0["recurring"]}
    r1 = {r["series_key"]: (r["kind"], r.get("status"), r.get("counted")) for r in d1["recurring"]}
    moved = {sk for sk in r0.keys() | r1.keys() if r0.get(sk) != r1.get(sk)} | ({series_key} if series_key else set())
    dates: dict[str, str] = {}
    for t in d1["txns"]:
        k = t.get("split_of") or t["transaction_id"]
        dates[k] = t["date"]
        if moved and f"{t['merchant_key']}|{'in' if t['amount_cents'] > 0 else 'out'}" in moved:
            changed.add(k)
    amounts = d1["bank_amounts"]
    return {"transactions": len(changed), "cents": sum(abs(amounts.get(k, 0)) for k in changed),
            "months": sorted({dates[k][:7] for k in changed if k in dates}),
            "safe_delta_cents": _safe_delta(d0, d1), "spend_delta_cents": _spend_all(d1) - _spend_all(d0)}


def _summary(target: str, action: str, scope: str, imp: dict, cat_label: str | None, n_parts: int) -> str:
    n, cents = imp["transactions"], imp["cents"]
    charges = f"{n} past charge{'s' if n != 1 else ''} ({engine._fmt(cents)})"
    if action == "split":
        text = f"Split into {n_parts} parts"
    elif action == "unsplit":
        text = "Back to one charge"
    elif target == "series":
        text = {"bill": "Tracked as a bill on your list", "not_bill": "Stops counting it in bills and safe to spend",
                "cancelled": "Marked cancelled; stops counting it in bills and safe to spend", "subscription": "Counted as a subscription",
                "keep": "Kept; it stays in bills"}[action]
    elif target == "bill":
        text = {"card": "Marked paid from a card", "elsewhere": "Marked paid elsewhere", "remove": "Removed from your list"}[action]
    elif target == "statement":
        text = {"map": f"Its statements now show on {cat_label}", "not_tracked": "Won't ask about it again",
                "new": "Added to your list; its statements show there"}[action]
    elif target == "txn" and scope == "this":
        text = "Applied to this charge only"
    elif not n:
        text = "Saved for future charges; no past charges changed"
    elif action == "confirm":
        text = f"Confirmed {charges}" + (f" as {cat_label}" if cat_label else "")
    else:
        text = f"Applied to {charges}"
    if target in ("txn", "merchant") and action in ("ignore", "transfer", "refund"):
        text += {"ignore": "; not counted as spending", "transfer": "; counted as a transfer",
                 "refund": f"; nets against {cat_label}" if cat_label else ""}[action]
    elif target in ("txn", "merchant") and action == "category" and cat_label:
        text += f"; now {cat_label}"
    d = imp["safe_delta_cents"]
    if d:
        text += f"; safe to spend {'+' if d > 0 else '−'}{engine._fmt(abs(d))}"
    return text
