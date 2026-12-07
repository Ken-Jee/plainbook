from __future__ import annotations

import json
import re
import statistics
from datetime import date, timedelta
from pathlib import Path

from . import bills as billsmod

TECH = ("subscriptions.tech",)


def read_seed(path: Path | None) -> list[dict]:
    if not path or not Path(path).is_file():
        return []
    raw = json.loads(Path(path).read_text())
    return [s for s in (raw.get("subscriptions") if isinstance(raw, dict) else raw) or [] if isinstance(s, dict)]


def _monthlyish(days: list[date]) -> bool:
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    return bool(gaps) and 24 <= statistics.median(gaps) <= 38


def _tokens(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (s or "").lower()) if len(w) >= 3}


def suggest(txns: list[dict], recurring: list[dict], tax, as_of: date, seeds: list[dict] | None = None,
            listed_keys: set[str] | None = None) -> list[dict]:
    seeds = seeds or []
    groups: dict[str, list[dict]] = {}
    for r in recurring:
        if r["active"] and r["kind"] in ("subscription", "bill") and any((r.get("category") or "").startswith(p) for p in TECH):
            groups.setdefault(r["merchant_key"], [])
    out: dict[str, dict] = {}
    for key, rows in groups.items():
        rows = sorted(rows + [t for t in txns if t["merchant_key"] == key and t["amount_cents"] < 0 and t not in rows], key=lambda t: t["date"])
        if not rows:
            continue
        days = sorted({date.fromisoformat(t["date"][:10]) for t in rows})
        series = next((r for r in recurring if r["merchant_key"] == key and r["active"] and r["kind"] in ("subscription", "bill")), None)
        recent = (as_of - days[-1]).days <= 45
        if not recent or not (series or (len(days) >= 2 and _monthlyish(days[-4:]))):
            continue
        last3 = [-t["amount_cents"] for t in rows[-3:]]
        moving = max(last3) - min(last3) > max(300, 0.15 * max(last3))
        amount = int(statistics.median(last3)) if moving else -rows[-1]["amount_cents"]
        if series and not moving:
            amount = series["typical_cents"]
        cadence = series["cadence"] if series and series["cadence"] in billsmod.KEYED_CADENCES else "monthly"
        nxt = billsmod.nth(days[-1], cadence, 1)
        while nxt < as_of - timedelta(days=5):
            nxt = billsmod.nth(nxt, cadence, 1)
        cat = rows[-1].get("category")
        if not cat or cat not in tax.nodes or not cat.startswith("subscriptions"):
            cat = "subscriptions.tech.software"
        tags = []
        basis = (f"{len(days)} charge{'s' if len(days) != 1 else ''} since {days[0].isoformat()[:7]}"
                 + (", detected as a plan" if series else "")
                 + ("; the amount moves, so this is the median of the last three" if moving else "; the latest charge"))
        if key in (listed_keys or set()):
            continue
        out[key] = {"label": rows[-1].get("merchant") or key, "amount_cents": amount, "cadence": cadence, "next_date": nxt.isoformat(),
                    "ends_on": None, "kind": "subscription", "tags": tags, "category": cat, "match_key": key, "basis": basis, "price_source": None}
    for sd in seeds:
        if not sd.get("label") or not (sd.get("amount_cents") or sd.get("ask_amount")):
            continue
        toks = _tokens(" ".join(sd.get("match") or []) or sd["label"])
        hit = next((k for k, v in out.items() if toks & _tokens(v["label"] + " " + k)), None)
        if hit is None and sd.get("match"):
            hit = next((t["merchant_key"] for t in sorted(txns, key=lambda t: t["date"], reverse=True)
                        if t["amount_cents"] < 0 and toks & _tokens(f"{t.get('merchant')} {t.get('name') or ''} {t['merchant_key']}")), None)
        base = out.get(hit, {}) if hit else {}
        cadence = sd.get("cadence") if sd.get("cadence") in billsmod.KEYED_CADENCES else base.get("cadence", "monthly")
        nxt = sd.get("next_date") or base.get("next_date")
        if not nxt and hit:
            last = max((t["date"][:10] for t in txns if t["merchant_key"] == hit and t["amount_cents"] < 0), default=None)
            if last:
                d = billsmod.nth(date.fromisoformat(last), cadence, 1)
                while d < as_of - timedelta(days=5):
                    d = billsmod.nth(d, cadence, 1)
                nxt = d.isoformat()
        cat = sd.get("category") if sd.get("category") in tax.nodes else base.get("category") or "subscriptions.tech.ai"
        row = {"label": sd["label"], "amount_cents": int(sd["amount_cents"]) if sd.get("amount_cents") else None, "cadence": cadence, "next_date": nxt, "ends_on": sd.get("ends_on"),
               "kind": sd.get("kind") if sd.get("kind") in billsmod.KEYED_KINDS else "subscription",
               "tags": list(dict.fromkeys((sd.get("tags") or []) + base.get("tags", []))), "category": cat, "match_key": hit,
               "basis": "your word" + (f" ({sd['said']})" if sd.get("said") else "") + ("; " + base["basis"] if base.get("basis") else ""),
               "price_source": sd.get("price_source")}
        out[hit or "seed:" + sd["label"].lower()] = row
    return sorted(out.values(), key=lambda r: -(r["amount_cents"] or 0))


def store(conn, rows: list[dict], stamp: str) -> dict:
    have_keys = {r[0] for r in conn.execute("SELECT match_key FROM bills WHERE match_key IS NOT NULL")} \
        | {r[0].rsplit("|", 1)[0] for r in conn.execute("SELECT series_key FROM bills WHERE series_key IS NOT NULL")}
    have_labels = {r[0].strip().lower() for r in conn.execute("SELECT label FROM bills")}
    added = skipped = 0
    for r in rows:
        if (r.get("match_key") and r["match_key"] in have_keys) or r["label"].strip().lower() in have_labels:
            skipped += 1
            continue
        day = int(r["next_date"][8:10]) if r.get("next_date") else None
        conn.execute("INSERT INTO bills(label, due_day, amount_cents, variable, category, source, created_at, updated_at, kind, cadence, next_date, "
                     "ends_on, tags, state, match_key, basis, price_source) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (r["label"][:60], day, r["amount_cents"], 0, r.get("category"), "suggested", stamp, stamp, r.get("kind") or "subscription",
                      r.get("cadence"), r.get("next_date"), r.get("ends_on"), ",".join(r.get("tags") or []) or None, "suggested",
                      r.get("match_key"), r.get("basis"), r.get("price_source")))
        have_labels.add(r["label"].strip().lower())
        if r.get("match_key"):
            have_keys.add(r["match_key"])
        added += 1
    return {"proposed": len(rows), "added": added, "skipped": skipped,
            "with_end_date": sum(1 for r in rows if r.get("ends_on")),
            "live_priced": sum(1 for r in rows if r.get("price_source"))}


def keyed_list(hub) -> list[dict]:
    d = hub.data()
    rows = {b["id"]: b for b in d["bills"]["bills"] if b.get("keyed")}
    out = []
    for r in engine_rows(hub):
        b = rows.get(r["id"], r)
        out.append({"id": r["id"], "label": r["label"], "state": r["state"], "kind": r["kind"], "amount_cents": r["amount_cents"],
                    "cadence": billsmod.cadence_of(r), "next_expected": b.get("next_expected") or r["next_date"], "last_charge": b.get("last_charge"),
                    "ends_on": r["ends_on"], "ended": bool(b.get("ended")), "tags": [t for t in (r["tags"] or "").split(",") if t],
                    "category": r["category"], "matched": bool(b.get("matched"))})
    return out


def engine_rows(hub) -> list[dict]:
    from . import hubdb
    return hubdb.rows(hub.hub, "SELECT * FROM bills WHERE active=1 AND (kind IS NOT NULL OR next_date IS NOT NULL OR cadence IS NOT NULL) ORDER BY state, amount_cents DESC")


