from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import date, datetime

DATA_TYPES = ("accounts", "balances", "transactions", "receipts", "documents", "bills", "budgets", "views")
MODES = ("read", "write")
REDACTIONS = ("masked", "full")
STUBBED = ()
META_TYPES = ("tokens", "grants", "audit")


class ScopeError(ValueError):
    pass


@dataclass(frozen=True)
class Scope:
    data_type: str
    mode: str
    accounts: tuple[str, ...] = ()
    date_from: str | None = None
    date_to: str | None = None
    redaction: str = "masked"

    def as_dict(self) -> dict:
        return {"data_type": self.data_type, "mode": self.mode, "accounts": list(self.accounts),
                "date_from": self.date_from, "date_to": self.date_to, "redaction": self.redaction}


def _iso_day(value, field: str) -> str:
    if not isinstance(value, str) or len(value) != 10:
        raise ScopeError(f"{field} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ScopeError(f"{field} must be YYYY-MM-DD") from None


def _accounts(value) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ScopeError("accounts must be a list")
    return tuple(value)


def _scope(item) -> Scope:
    if isinstance(item, Scope):
        return item
    if isinstance(item, dict):
        return Scope(data_type=item["data_type"], mode=item["mode"], accounts=_accounts(item.get("accounts")),
                     date_from=item.get("date_from"), date_to=item.get("date_to"),
                     redaction=item.get("redaction") or "masked")
    if isinstance(item, (tuple, list)):
        if len(item) == 2:
            return Scope(data_type=item[0], mode=item[1])
        if len(item) == 6:
            return Scope(data_type=item[0], mode=item[1], accounts=_accounts(item[2]), date_from=item[3],
                         date_to=item[4], redaction=item[5] or "masked")
    raise ScopeError("a scope spec is a Scope, a dict, a (data_type, mode) pair, or a six-part tuple")


def parse(item) -> Scope:
    if isinstance(item, dict):
        extra = sorted(set(item) - {"data_type", "mode", "accounts", "date_from", "date_to", "redaction"})
        if extra:
            raise ScopeError(f"unknown scope field {extra[0][:40]}")
    scope = _scope(item)
    if scope.data_type in META_TYPES:
        raise ScopeError(f"{scope.data_type} is meta; an agent token can never hold it")
    if scope.data_type not in DATA_TYPES:
        raise ScopeError("unknown data type")
    if scope.data_type in STUBBED:
        raise ScopeError(f"{scope.data_type} is not available to agents yet")
    if scope.mode not in MODES:
        raise ScopeError("mode must be read or write")
    if scope.redaction not in REDACTIONS:
        raise ScopeError("redaction must be masked or full")
    if not all(isinstance(a, str) and 0 < len(a) <= 120 for a in scope.accounts):
        raise ScopeError("each account must be an id of at most 120 characters")
    for field in ("date_from", "date_to"):
        value = getattr(scope, field)
        if value is None:
            continue
        normalised = _iso_day(value, field)
        if normalised != value:
            scope = replace(scope, **{field: normalised})
    if scope.date_from and scope.date_to and scope.date_from > scope.date_to:
        raise ScopeError("date_from is after date_to")
    return scope


@dataclass(frozen=True)
class Grant:
    allowed: frozenset = frozenset()
    scopes: tuple[Scope, ...] = ()

    @classmethod
    def of(cls, *items) -> "Grant":
        specs = tuple(_scope(item) for item in items)
        return cls(frozenset((s.data_type, s.mode) for s in specs), specs)


def to_json(grant: Grant) -> str:
    return json.dumps([s.as_dict() for s in grant.scopes], sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def from_json(text: str | None) -> Grant:
    if not text:
        return Grant()
    specs = json.loads(text)
    if not isinstance(specs, list):
        raise ScopeError("scopes_json is not a list")
    return Grant.of(*specs)


def _day(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
        except ValueError:
            return None
    return None


def matches(scope: Scope, data_type: str, mode: str, account: str | None = None, date=None) -> bool:
    if scope.data_type != data_type or scope.mode != mode:
        return False
    if scope.accounts and (account is None or account not in scope.accounts):
        return False
    if scope.date_from is not None or scope.date_to is not None:
        day = _day(date)
        if day is None:
            return False
        lo, hi = _day(scope.date_from), _day(scope.date_to)
        if lo is not None and day < lo:
            return False
        if hi is not None and day > hi:
            return False
    return True


def allows(grant: Grant | None, data_type: str, mode: str, account: str | None = None, date=None) -> bool:
    if grant is None or data_type not in DATA_TYPES or data_type in STUBBED or data_type in META_TYPES or mode not in MODES:
        return False
    for scope in grant.scopes:
        if matches(scope, data_type, mode, account, date):
            return True
    return not grant.scopes and (data_type, mode) in grant.allowed


def redaction_for(grant: Grant | None, data_type: str, mode: str, account: str | None = None, date=None) -> str | None:
    if not allows(grant, data_type, mode, account, date):
        return None
    for scope in grant.scopes:
        if matches(scope, data_type, mode, account, date):
            return scope.redaction if scope.redaction in REDACTIONS else "masked"
    return "masked"


def guard_meta(data_type: str) -> str:
    if data_type in META_TYPES:
        raise PermissionError(f"agents never reach {data_type}: tokens, grants and the audit log are meta, not data")
    return data_type
