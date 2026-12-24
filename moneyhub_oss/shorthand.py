from __future__ import annotations

import json
import os
import sqlite3
import sys
import unicodedata
from datetime import date, timedelta
from pathlib import Path

COMMANDS = ("bal", "spent", "due", "subs", "txn", "cats", "trial")
USAGE = {
    "bal": "bal [--json]",
    "spent": "spent [week|month|YYYY-MM] [--json]",
    "due": "due [days] [--json]",
    "subs": "subs [--json]",
    "txn": "txn <search> [--limit N] [--json]",
    "cats": "cats [month|YYYY-MM] [--json]",
    "trial": "trial [--json]",
    "aliases": "plainbook aliases",
}
ALLOWED = {"accounts", "balances", "transactions", "bills"}
_AS_JSON = False


def alias_lines() -> str:
    return "\n".join(f"alias {name}='plainbook short {name}'" for name in COMMANDS)


def _data_dir() -> Path:
    return Path(os.path.expanduser(os.environ.get("MONEYHUB_DATA_DIR") or "/data"))


def _bank_db() -> Path:
    raw = os.environ.get("MONEYHUB_BANK_DB")
    return Path(os.path.expanduser(raw)) if raw else _data_dir() / "bank.sqlite"


def _hub_db() -> Path:
    return _data_dir() / "hub.sqlite"


class _StoreNotReady(Exception):
    pass


class _Store:
    def __init__(self, bank_db: Path, hub_db: Path):
        from . import migrations
        from .source import MoneySource
        self.money = MoneySource(bank_db)
        self.hub = None
        try:
            self.hub = sqlite3.connect(f"file:{hub_db}?mode=ro", uri=True)
            self.hub.row_factory = sqlite3.Row
            try:
                current = migrations.version(self.hub) >= migrations.HEAD
            except sqlite3.Error:
                current = False
            try:
                seeded = bool(self.hub.execute("SELECT 1 FROM taxonomy LIMIT 1").fetchone())
            except sqlite3.Error:
                seeded = False
            if not current or not seeded:
                raise _StoreNotReady
        except BaseException:
            if self.hub is not None:
                self.hub.close()
            self.money.close()
            raise

    def close(self) -> None:
        self.money.close()
        self.hub.close()


def _open_store():
    bank, hub = _bank_db(), _hub_db()
    for path in (bank, hub):
        if not path.exists():
            print(f"plainbook: no store at {path}; set MONEYHUB_DATA_DIR or run `plainbook demo`", file=sys.stderr)
            return None, 3
    try:
        return _Store(bank, hub), 0
    except _StoreNotReady:
        print(f"plainbook: the store at {hub} needs an upgrade; run `plainbook migrate`", file=sys.stderr)
        return None, 3
    except (sqlite3.Error, OSError) as e:
        print(f"plainbook: cannot read the store under {_data_dir()}: {e}; set MONEYHUB_DATA_DIR", file=sys.stderr)
        return None, 3


def _query(store):
    from .agents import query as query_mod, scopes
    grant = scopes.Grant.of(*(scopes.Scope(name, "read", redaction="full") for name in ALLOWED))
    return query_mod.Query(store, grant)


def _money(cents) -> str:
    if cents is None:
        return ""
    n = int(cents)
    sign = "-" if n < 0 else ""
    n = abs(n)
    return f"{sign}${n // 100:,}.{n % 100:02d}"


def _clean(value) -> str:
    if value is None:
        return ""
    out = []
    for ch in str(value):
        if ch in "\t\r\n":
            out.append(" ")
        elif unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp"):
            continue
        else:
            out.append(ch)
    return "".join(out).strip()


def _table(headers: list[str], rows: list[list[str]], right=(), color: bool = False) -> str:
    width = [len(h) for h in headers]
    clean_rows = []
    for row in rows:
        cells = [_clean(cell) for cell in row]
        cells += [""] * (len(headers) - len(cells))
        clean_rows.append(cells)
        for i, cell in enumerate(cells):
            width[i] = max(width[i], len(cell))

    def line(cells):
        parts = []
        for i, cell in enumerate(cells):
            parts.append(cell.rjust(width[i]) if i in right else cell.ljust(width[i]))
        return "  ".join(parts).rstrip()

    out = [line(headers)] + [line(cells) for cells in clean_rows]
    if color:
        out[0] = "\x1b[1m" + out[0] + "\x1b[0m"
    return "\n".join(out)


def _color(stream) -> bool:
    return stream.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"


def _json(value) -> None:
    print(json.dumps(value, ensure_ascii=True))


def _parse(argv: list[str], values=()):
    args, opts, i = [], {}, 0
    while i < len(argv):
        item = argv[i]
        if item in ("-h", "--help"):
            opts["help"] = True
            i += 1
        elif item == "--json":
            opts["json"] = True
            i += 1
        elif item.startswith("--") and "=" in item:
            key, value = item[2:].split("=", 1)
            if key not in values:
                return None, None, f"unknown option --{key}"
            opts[key] = value
            i += 1
        elif item.startswith("--"):
            key = item[2:]
            if key not in values:
                return None, None, f"unknown option {item}"
            if i + 1 >= len(argv):
                return None, None, f"{item} needs a value"
            opts[key] = argv[i + 1]
            i += 2
        elif item.startswith("-") and item != "-":
            return None, None, f"unknown option {item}"
        else:
            args.append(item)
            i += 1
    return args, opts, None


def _bad(cmd: str, message: str) -> int:
    print(f"plainbook {cmd}: {message}", file=sys.stderr)
    print(f"usage: {USAGE[cmd]}", file=sys.stderr)
    return 2


def _dispatch(cmd: str, argv, impl, values=()) -> int:
    args, opts, error = _parse(list(sys.argv[1:] if argv is None else argv), values)
    if error:
        return _bad(cmd, error)
    if opts.get("help"):
        print(f"usage: {USAGE[cmd]}")
        return 0
    _set_json(bool(opts.get("json")))
    return impl(args, opts)


def _run(cmd: str, impl) -> int:
    store, code = _open_store()
    if store is None:
        return code
    try:
        return impl(store, _query(store))
    except (ValueError, PermissionError) as e:
        return _bad(cmd, str(e))
    finally:
        store.close()


def _bal(args, opts):
    if args:
        return _bad("bal", "takes no arguments")
    return _run("bal", _bal_rows)


def _bal_rows(store, q):
    result = q.get_balances()
    if _json_mode():
        _json(result)
        return 0
    rows = []
    for account in result["balances"]:
        untrusted = account.get("untrusted") or {}
        name = untrusted.get("name") or untrusted.get("official_name") or account["account_id"]
        kind = "/".join(part for part in (account.get("type"), account.get("subtype")) if part)
        rows.append([name, kind, _money(account.get("current_cents")), _money(account.get("available_cents"))])
    print(_table(["ACCOUNT", "TYPE", "BALANCE", "AVAILABLE"], rows, right={2, 3}, color=_color(sys.stdout)))
    print(f"Net worth {_money(result.get('net_worth_cents'))}")
    return 0


def _spent(args, opts):
    if len(args) > 1:
        return _bad("spent", "takes at most one period")
    period = args[0] if args else "this_month"
    if period == "week":
        period = "this_week"
    elif period == "month":
        period = "this_month"
    return _run("spent", lambda store, q: _spent_rows(store, q, period))


def _spent_rows(store, q, period):
    result = q.spending_summary(period)
    if _json_mode():
        _json(result)
        return 0
    total = result["total_cents"] or 0
    rows = []
    for item in result["by_category"]:
        share = f"{100 * item['amount_cents'] / total:.0f}%" if total else "0%"
        rows.append([item["label"] or item["category"], _money(item["amount_cents"]), share])
    print(_table(["CATEGORY", "SPENT", "SHARE"], rows, right={1, 2}, color=_color(sys.stdout)))
    print(f"Spent {_money(total)} from {result['from']} to {result['to']} over {result['transaction_count']} charges; "
          f"income {_money(result['income_cents'])}")
    return 0


def _cats(args, opts):
    if len(args) > 1:
        return _bad("cats", "takes at most one month")
    period = args[0] if args else "this_month"
    if period == "month":
        period = "this_month"
    return _run("cats", lambda store, q: _cats_rows(store, q, period))


def _cats_rows(store, q, period):
    result = q.spending_summary(period)
    if _json_mode():
        _json(result)
        return 0
    total = result["total_cents"] or 0
    rows = []
    for item in result["by_category"]:
        share = f"{100 * item['amount_cents'] / total:.0f}%" if total else "0%"
        rows.append([item["label"] or item["category"], item["path"], _money(item["amount_cents"]), share])
    print(_table(["CATEGORY", "PATH", "SPENT", "SHARE"], rows, right={2, 3}, color=_color(sys.stdout)))
    print(f"Spent {_money(total)} from {result['from']} to {result['to']} over {result['transaction_count']} charges")
    return 0


def _subs(args, opts):
    if args:
        return _bad("subs", "takes no arguments")
    return _run("subs", _subs_rows)


def _subs_rows(store, q):
    result = q.list_subscriptions()
    if _json_mode():
        _json(result)
        return 0
    rows = []
    for item in result["subscriptions"]:
        untrusted = item.get("untrusted") or {}
        name = untrusted.get("merchant") or untrusted.get("merchant_key") or item["series_key"]
        rows.append([name, item["cadence"], _money(item["typical_cents"]), _money(item["yearly_cents"]),
                     item.get("next_expected") or "", item.get("last_seen") or ""])
    print(_table(["SUBSCRIPTION", "CADENCE", "EACH", "YEARLY", "NEXT", "LAST"], rows, right={2, 3},
                 color=_color(sys.stdout)))
    print(f"{result['count']} subscriptions, {_money(result['monthly_cents'])}/month, {_money(result['yearly_cents'])}/year")
    return 0


def _due(args, opts):
    days = 14
    if len(args) > 1:
        return _bad("due", "takes at most one number of days")
    if args:
        try:
            days = int(args[0])
        except ValueError:
            return _bad("due", "days must be a whole number")
        if not 0 <= days <= 365:
            return _bad("due", "days must be from 0 to 365")
    return _run("due", lambda store, q: _due_rows(store, q, days))


def _plan(store) -> dict:
    """The dates the app shows, from the same code, without writing to its store."""
    import threading
    from types import SimpleNamespace
    from .api import Hub

    class ReadOnly(Hub):
        def __init__(self):
            self.cfg = SimpleNamespace(bank_db=_bank_db(), hub_db=_hub_db(), data_dir=_data_dir())
            self.money, self.hub, self.lock, self._version, self._cache = store.money, store.hub, threading.RLock(), 0, None

        def _store_reconcile(self, recon, key):
            pass
    return ReadOnly().data()["projection"]


def _due_rows(store, q, days):
    from . import bills as billsmod
    from .agents.query import bill_sort_key, today as agent_today
    start = agent_today()
    end = start + timedelta(days=days)
    result, plan = q.list_bills(), _plan(store)
    items = []
    for bill in result["bills"]:
        key = bill["id"] if isinstance(bill["id"], str) else f"bill:{bill['id']}"
        if key in plan["series"]:  # the app's own dates: a late bill, a moved one on its new day, none that you skipped
            o = plan["series"][key]["next"]
            if o and o["date"] <= end.isoformat():
                items.append({**bill, "due_on": o["date"], "amount_cents": o["amount_cents"], "late": o["late"]})
            continue
        # A bank bill's next date already skips a charge paid today; its earlier dates are not due again.
        after = bill.get("next_date") if bill.get("origin") == "bank" else None
        found = billsmod.occurrences(bill, max(start, date.fromisoformat(after)) if after else start, end, start)
        if not found:
            continue
        items.append({**bill, "due_on": found[0].isoformat()})
    items.sort(key=lambda item: bill_sort_key(item, "due_on"))
    if _json_mode():
        _json({"bills": items, "count": len(items), "days": days, "from": start.isoformat(), "to": end.isoformat()})
        return 0
    rows = []
    for item in items:
        untrusted = item.get("untrusted") or {}
        name = untrusted.get("label") or untrusted.get("note") or f"bill {item['id']}"
        amount = _money(item.get("amount_cents"))
        if item.get("variable") and amount:
            amount = "~" + amount
        rows.append([item["due_on"], name, amount, item.get("cadence") or ""])
    print(_table(["DUE", "BILL", "AMOUNT", "CADENCE"], rows, right={2}, color=_color(sys.stdout)))
    print(f"{len(items)} bills due in the next {days} days")
    return 0


def _trial(args, opts):
    if args:
        return _bad("trial", "takes no arguments")
    return _run("trial", _trial_rows)


def _trial_rows(store, q):
    from . import trials
    from .agents.query import today as agent_today
    rows = [dict(row) for row in store.hub.execute(
        "SELECT * FROM bills WHERE trial_state IS NOT NULL ORDER BY trial_ends_on, id")]
    items = trials.banner(rows, agent_today())
    if _json_mode():
        _json({"trials": items, "count": len(items)})
        return 0
    table = []
    for item in items:
        table.append([item.get("trial_ends_on") or "", item.get("days_left"), _money(item.get("amount_cents")),
                      item.get("label") or "", item.get("phase") or ""])
    print(_table(["ENDS", "DAYS", "AMOUNT", "TRIAL", "PHASE"], table, right={1, 2}, color=_color(sys.stdout)))
    print(f"{len(items)} free trials converting soon")
    return 0


def _txn(args, opts):
    if not args:
        return _bad("txn", "needs a search")
    try:
        limit = int(opts.get("limit", 100))
    except (TypeError, ValueError):
        return _bad("txn", "--limit must be a whole number")
    if not 1 <= limit <= 500:
        return _bad("txn", "--limit must be from 1 to 500")
    text = " ".join(args)
    return _run("txn", lambda store, q: _txn_rows(store, q, text, limit))


def _txn_rows(store, q, text, limit):
    result = q.search_transactions(text, None, None, None, limit)
    if _json_mode():
        _json(result)
        return 0
    rows = []
    for item in result["items"]:
        untrusted = item.get("untrusted") or {}
        name = untrusted.get("merchant") or untrusted.get("name") or untrusted.get("merchant_name") or ""
        rows.append([item["date"], name, item.get("category_path") or item.get("category") or "", _money(item.get("amount_cents"))])
    print(_table(["DATE", "MERCHANT", "CATEGORY", "AMOUNT"], rows, right={3}, color=_color(sys.stdout)))
    if result.get("truncated"):
        print(f"{result['count']} of {result['total']} matches")
    return 0


def _json_mode() -> bool:
    return _AS_JSON


def _set_json(value: bool) -> None:
    global _AS_JSON
    _AS_JSON = value


def bal(argv=None) -> int:
    return _dispatch("bal", argv, _bal)


def spent(argv=None) -> int:
    return _dispatch("spent", argv, _spent)


def due(argv=None) -> int:
    return _dispatch("due", argv, _due)


def subs(argv=None) -> int:
    return _dispatch("subs", argv, _subs)


def txn(argv=None) -> int:
    return _dispatch("txn", argv, _txn, values=("limit",))


def cats(argv=None) -> int:
    return _dispatch("cats", argv, _cats)


def trial(argv=None) -> int:
    return _dispatch("trial", argv, _trial)


def aliases(argv=None) -> int:
    args, opts, error = _parse(list(sys.argv[1:] if argv is None else argv))
    if error:
        return _bad("aliases", error)
    if opts.get("help"):
        print(f"usage: {USAGE['aliases']}")
        return 0
    if args:
        return _bad("aliases", "takes no arguments")
    print(alias_lines())
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(f"usage: plainbook short <{'|'.join(COMMANDS)}> [args]")
        return 0 if argv else 2
    name, rest = argv[0], argv[1:]
    handler = {"bal": bal, "spent": spent, "due": due, "subs": subs, "txn": txn, "cats": cats, "trial": trial}.get(name)
    if handler is None:
        print(f"plainbook short: unknown command {name}", file=sys.stderr)
        print(f"usage: plainbook short <{'|'.join(COMMANDS)}> [args]", file=sys.stderr)
        return 2
    return handler(rest)
