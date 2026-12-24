from __future__ import annotations

from datetime import date

from . import engine, hubdb
from . import entries as entriesmod
from .receipts import match as rmatch


def build(money, hub, as_of: date, outside: bool = False) -> dict:
    """The finished rows every figure is added up from: the bank's dollar charges and cash entries, with the person's
    sorting, splits and receipts applied. With `outside`, the same for the accounts that the totals leave out."""
    tax = hubdb.load_taxonomy(hub)
    merchants = {r["merchant_key"]: r for r in hubdb.rows(hub, "SELECT * FROM merchants")}
    overrides = {r["transaction_id"]: r for r in hubdb.rows(hub, "SELECT * FROM txn_overrides")}
    rules = hubdb.rows(hub, "SELECT * FROM rules ORDER BY id")
    accounts = money.accounts()
    excluded = {a["account_id"] for a in accounts if a.get("currency_excluded")}
    raw = [t for t in money.transactions() if (t["currency"] == "USD" and t["account_id"] not in excluded) != outside]
    bank_amounts = {t["transaction_id"]: t["amount_cents"] for t in raw}
    entry_rows = [] if outside else hubdb.rows(hub, "SELECT * FROM entries ORDER BY id")
    entry_match = entriesmod.match_bank(entry_rows, raw)
    extra = entriesmod.raw_rows(entry_rows, entry_match, as_of)
    if engine.settle_days(raw, set(entry_match.values()), as_of) or extra:
        raw = sorted(raw + extra, key=lambda t: t["date"], reverse=True)
    splits: dict[str, list[dict]] = {}
    for p in hubdb.rows(hub, "SELECT * FROM txn_splits ORDER BY transaction_id, part"):
        splits.setdefault(p["transaction_id"], []).append(p)
    rside = rmatch.side(hub)
    receipt_cats = {ln["transaction_id"]: ln["category"] for ln in rside["links"] if ln["state"] == "linked" and ln["category"]
                    and engine.receipt_counts(rside["receipts"].get(ln["receipt_id"]) or {})}
    txns = engine.apply_splits(engine.apply_overlays(raw, merchants, overrides, rules, tax, receipt_cats), splits, tax, overrides)
    engine.mark_upcoming(txns, as_of)
    return {"tax": tax, "merchants": merchants, "overrides": overrides, "rules": rules, "accounts": accounts,
            "bank_amounts": bank_amounts, "entries": entry_rows, "entry_match": entry_match, "splits": splits,
            "receipts": rside, "txns": txns}
