from __future__ import annotations

import json
import sqlite3
from contextlib import nullcontext

from ... import engine, hubdb
from ...receipts import categorize, identity, match
from ...receipts import store as rstore


def _shipping(amount: int) -> dict:
    return {"raw_text": "Shipping", "description": "Shipping", "qty": 1, "unit_cents": amount,
            "line_cents": amount, "discount_cents": 0, "tax_cents": 0, "category": None,
            "cat_source": None, "confidence": "plain"}


def _lines(order: dict) -> list[dict]:
    lines = []
    for item in order.get("items") or ():
        lines.append({"raw_text": item.get("title"), "description": item.get("title"),
                      "qty": item.get("qty"), "unit_cents": item.get("unit_cents"),
                      "line_cents": item.get("total_cents"), "discount_cents": 0, "tax_cents": 0,
                      "category": None, "cat_source": None, "confidence": "plain"})
    shipping = int(order.get("shipping_cents") or 0)
    if shipping:
        lines.append(_shipping(shipping))
    return lines


def _exists(conn, key: str | None) -> bool:
    if not key:
        return False
    return conn.execute("SELECT 1 FROM receipts WHERE identity_key=? LIMIT 1", (key,)).fetchone() is not None


def load_orders(hub, result, sha: str) -> int:
    conn = hub.hub
    added = 0
    new_ids = []
    stamp = hubdb.now()
    with getattr(hub, "lock", None) or nullcontext():
        conn.execute("BEGIN IMMEDIATE")
        try:
            for order in result.rows:
                items = _lines(order)
                total = order.get("total_cents")
                key, _ = identity.identity_key(order.get("merchant"), None, order.get("order_id"),
                                               order.get("date"), total, len(items))
                if _exists(conn, key):
                    continue
                subtotal = sum(int(item.get("line_cents") or 0) for item in items)
                base = {"source": "order", "status": "decoded", "store": order.get("merchant"),
                        "txn_number": order.get("order_id"), "purchased_at": order.get("date"),
                        "subtotal_cents": subtotal, "tax_cents": order.get("tax_cents"),
                        "total_cents": total, "item_count": len(items), "identity_key": key,
                        "checks": json.dumps({"intake": {"source": f"order:{order.get('source')}", "sha": sha,
                                                       "currency": order.get("currency")}}),
                        "engine": "order", "decoded_at": stamp, "items": items, "stamp": stamp}
                rid = rstore.add_receipt(conn, **base)
                new_ids.append(rid)
                added += 1
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        for rid in new_ids:
            try:
                categorize.after_decode(conn, rid, hub.cfg.bank_db)
            except (sqlite3.Error, OSError):
                pass
        for order in result.rows:
            merchant = order.get("merchant")
            match.learn(conn, merchant, engine.merchant_key(merchant, merchant))
        if result.rows:
            try:
                match.run_job(conn, hub.cfg.bank_db)
            except (sqlite3.Error, OSError):
                pass
    bump = getattr(hub, "_bump", None)
    if bump:
        bump()
    return added
