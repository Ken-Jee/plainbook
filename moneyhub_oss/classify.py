from __future__ import annotations

import statistics
from collections import defaultdict

from . import hubdb
from .engine import CONFIDENCE_BAR, rule_key
from .taxonomy import Taxonomy

BATCH = 60
KNOWN_SOURCES = ("rule", "merchant", "edit")


def profile(txns: list[dict]) -> list[dict]:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for t in txns:
        groups[(t["merchant_key"], t["amount_cents"] > 0)].append(t)
    out = []
    for (key, inflow), items in groups.items():
        amts = [abs(t["amount_cents"]) for t in items]
        names = sorted({(t.get("name") or "")[:60] for t in items})[:3]
        plaid = sorted({t.get("category_detailed") or t.get("category_primary") or "" for t in items})[:3]
        chans = sorted({t.get("payment_channel") or "" for t in items})
        months = sorted({t["date"][:7] for t in items})
        both = (key, not inflow) in groups
        out.append({
            "key": rule_key(key, inflow) if both else key, "merchant_key": key,
            "inflow": inflow, "label": items[0]["merchant"], "names": names, "count": len(items),
            "median_cents": int(statistics.median(amts)), "total_cents": sum(amts), "min_cents": min(amts), "max_cents": max(amts),
            "months": len(months), "first": months[0], "last": months[-1], "plaid": plaid, "channels": chans,
            "current": items[0]["category"], "current_source": items[0]["category_source"],
        })
    out.sort(key=lambda r: -r["total_cents"])
    return out


def apply_classification(conn, items: list[dict], tax: Taxonomy, profile_by_key: dict[str, dict]) -> dict:
    stamp = hubdb.now()
    applied = unconfirmed = skipped = 0
    for it in items:
        key = it.get("key")
        cat = it.get("category")
        if key not in profile_by_key or cat not in tax.nodes or tax.nodes[cat].get("archived"):
            skipped += 1
            continue
        try:
            conf = float(it.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        conf = 0.0 if conf != conf else max(0.0, min(1.0, conf))
        existing = conn.execute("SELECT * FROM merchants WHERE merchant_key=?", (key,)).fetchone()
        if existing and existing["source"] != "model" and existing["category"]:
            skipped += 1
            continue
        conn.execute(
            "INSERT INTO merchants(merchant_key, label, category, updated_at, confidence, source, what, reason, confirmed, kind) "
            "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(merchant_key) DO UPDATE SET category=excluded.category, confidence=excluded.confidence, "
            "source=excluded.source, what=excluded.what, reason=excluded.reason, kind=excluded.kind, updated_at=excluded.updated_at",
            (key, existing["label"] if existing else None, cat, stamp, conf, "model", (it.get("what") or "")[:80], (it.get("reason") or "")[:160],
             0, (it.get("kind") or None)))
        applied += 1
        if conf < CONFIDENCE_BAR:
            unconfirmed += 1
    return {"applied": applied, "unconfirmed": unconfirmed, "skipped": skipped}


def run_full(conn, txns: list[dict], classifier=None, only_unknown: bool = False, log=print, deadline: float | None = None) -> dict:
    import time
    tax = hubdb.load_taxonomy(conn)
    prof = profile(txns)
    if only_unknown:
        known = {r[0] for r in conn.execute("SELECT merchant_key FROM merchants WHERE category IS NOT NULL")}
        prof = [p for p in prof if p["key"] not in known and p["current_source"] not in KNOWN_SOURCES]
    counts = {"clusters": len(prof), "applied": 0, "unconfirmed": 0, "skipped": 0, "batches": 0, "skipped_batches": 0}
    if not prof or classifier is None:
        return counts
    by_key = {p["key"]: p for p in prof}
    for i in range(0, len(prof), BATCH):
        if deadline is not None and time.monotonic() >= deadline:
            counts["skipped_batches"] = (len(prof) - i + BATCH - 1) // BATCH
            log(f"time budget reached: {counts['skipped_batches']} batches left for the next pass")
            break
        r = apply_classification(conn, classifier(prof[i:i + BATCH]) or [], tax, by_key)
        for k in ("applied", "unconfirmed", "skipped"):
            counts[k] += r[k]
        counts["batches"] += 1
        log(f"batch {counts['batches']}: {r['applied']} applied, {r['unconfirmed']} unconfirmed, {r['skipped']} skipped")
    return counts
