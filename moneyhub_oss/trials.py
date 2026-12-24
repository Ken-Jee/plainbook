from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from . import bills as billsmod

STATES = ("suggested", "confirmed", "cancelled", "converted")
BANNER_DAYS = 7
REMINDERS = (("7d", 2, 7), ("1d", 0, 1))
STATE_FILE = "trial-push.json"
QUIET_FROM, QUIET_UNTIL = 22, 7
RECENT_START_DAYS = 200
MIN_GAP_DAYS = 28
ACTIVE_DAYS = 45
DEFAULT_CAT = "subscriptions.other"


def _norm(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _day(s: str | None) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def fmt_day(d: date) -> str:
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"


def money(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def from_series(txns: list[dict], recurring: list[dict], as_of: date) -> list[dict]:
    if not txns:
        return []
    start = min(date.fromisoformat(t["date"][:10]) for t in txns)
    out = []
    for r in recurring:
        if not r.get("active") or r.get("kind") != "subscription" or r.get("cadence") not in billsmod.KEYED_CADENCES:
            continue
        key = r["merchant_key"]
        first = date.fromisoformat(r["first_seen"][:10])
        mine = [t for t in txns if t["merchant_key"] == key and date.fromisoformat(t["date"][:10]) < first]
        check = [t for t in mine if -100 <= t["amount_cents"] <= 0 and (first - date.fromisoformat(t["date"][:10])).days <= ACTIVE_DAYS]
        if check:
            basis = f"its first charge ({first.isoformat()}) came after a ${-check[-1]['amount_cents'] / 100:.2f} charge from the same merchant: a free trial's start"
        elif not mine and (first - start).days >= MIN_GAP_DAYS * 2 and (as_of - first).days <= RECENT_START_DAYS:
            basis = (f"{r['occurrences']} charges since {first.isoformat()[:7]} and none from this merchant in the {(first - start).days} days of bank "
                     f"history before, so it may have started as a free trial")
        else:
            continue
        out.append(_row(r["merchant"], r["typical_cents"], r["cadence"], first, as_of, basis, key, r.get("category")))
    return out


def _row(label: str, amount: int | None, cadence: str, ends: date, as_of: date, basis: str, key: str | None, cat: str | None) -> dict:
    nxt = ends
    while nxt < as_of - timedelta(days=5):
        nxt = billsmod.nth(nxt, cadence, 1)
    return {"label": label[:60], "amount_cents": amount or None, "cadence": cadence, "next_date": nxt.isoformat(), "trial_ends_on": ends.isoformat(),
            "kind": "subscription", "category": cat, "match_key": key, "basis": basis, "converted": ends <= as_of}


def store(conn, rows: list[dict], stamp: str, tax_nodes=None) -> dict:
    added = attached = skipped = 0
    for r in rows:
        have = [dict(x) for x in conn.execute("SELECT id, label, state, trial_state, match_key FROM bills")]
        hit = [h for h in have if _norm(h["label"]) == _norm(r["label"]) or (r.get("match_key") and h["match_key"] == r["match_key"])]
        cat = r.get("category") if (r.get("category") or "").startswith("subscriptions") and (tax_nodes is None or r["category"] in tax_nodes) else DEFAULT_CAT
        if hit:
            h = hit[0]
            if len(hit) == 1 and h["state"] == "suggested" and not h["trial_state"]:
                conn.execute("UPDATE bills SET trial_state='suggested', trial_ends_on=?, basis=COALESCE(basis || '; ', '') || ?, updated_at=? WHERE id=?",
                             (r["trial_ends_on"], r["basis"], stamp, h["id"]))
                attached += 1
            else:
                skipped += 1
            continue
        day = int(r["next_date"][8:10])
        conn.execute("INSERT INTO bills(label, due_day, amount_cents, variable, category, source, created_at, updated_at, kind, cadence, next_date, "
                     "state, match_key, basis, trial_state, trial_ends_on) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (r["label"], day, r["amount_cents"], 0, cat, "suggested", stamp, stamp, "subscription", r["cadence"],
                      r["next_date"], "suggested", r.get("match_key"), r["basis"], "suggested", r["trial_ends_on"]))
        added += 1
    return {"proposed": len(rows), "added": added, "attached": attached, "skipped": skipped,
            "converted": sum(1 for r in rows if r["converted"]), "without_amount": sum(1 for r in rows if not r["amount_cents"])}


def phase(row: dict, today: date) -> str | None:
    ends = _day(row.get("trial_ends_on"))
    if row.get("trial_state") != "confirmed" or row.get("state") != "confirmed" or not row.get("active", 1) or ends is None:
        return None
    left = (ends - today).days
    if left <= 0:
        return "converted"
    return "upcoming" if left <= BANNER_DAYS else None


def view(row: dict, today: date) -> dict:
    ends = _day(row.get("trial_ends_on"))
    ph = phase(row, today)
    amt = row.get("amount_cents")
    label = row["label"]
    if ends is None:
        return {"id": row["id"], "label": label, "trial_state": row.get("trial_state"), "trial_ends_on": None, "phase": None}
    left = (ends - today).days
    if ph == "converted":
        eyebrow = f"FREE TRIAL ENDED {fmt_day(ends).upper()}"
        line = f"{label} now charges {money(amt)}" if amt else f"{label} is now paid"
        hint = "Cancelled it? Tell the app. Keeping it makes it a normal subscription."
    else:
        eyebrow = f"FREE TRIAL ENDS {fmt_day(ends).upper()}"
        line = f"{label} will charge {money(amt)}" if amt else f"{label} starts charging"
        hint = "Cancel before then if you don't want it."
    return {"id": row["id"], "label": label, "trial_state": row.get("trial_state"), "trial_ends_on": ends.isoformat(), "days_left": left,
            "amount_cents": amt, "cadence": billsmod.cadence_of(row), "phase": ph, "eyebrow": eyebrow, "line": line, "hint": hint,
            "note": (f"Free trial ends {fmt_day(ends)}" if left > 0 else f"Free trial ended {fmt_day(ends)}"),
            "actions": ["cancelled", "keep"] if row.get("trial_state") == "confirmed" else [], "basis": row.get("basis")}


def banner(rows: list[dict], today: date) -> list[dict]:
    items = [view(r, today) for r in rows if phase(r, today)]
    return sorted(items, key=lambda v: (v["phase"] != "converted", v["trial_ends_on"], v["id"]))


def cancel_end(row: dict, today: date) -> str:
    ends = _day(row.get("trial_ends_on"))
    return (ends - timedelta(days=1)).isoformat() if ends and ends > today else today.isoformat()


def due(rows: list[dict], today: date, sent: dict) -> list[dict]:
    out = []
    for r in rows:
        ends = _day(r.get("trial_ends_on"))
        if r.get("trial_state") != "confirmed" or r.get("state") != "confirmed" or not r.get("active", 1) or ends is None:
            continue
        left = (ends - today).days
        for name, lo, hi in REMINDERS:
            key = f"{r['id']}:{ends.isoformat()}:{name}"
            if lo <= left <= hi and key not in sent:
                when = "today" if left == 0 else "tomorrow" if left == 1 else fmt_day(ends)
                out.append({"key": key, "reminder": name,
                            "title": f"Free trial ends {when}",
                            "body": f"{r['label']}: the free trial ends {fmt_day(ends)}. Cancel before then if you don't want it."})
                break
    return out


def read_state(path: Path) -> dict:
    try:
        raw = json.loads(Path(path).read_text())
        return raw if isinstance(raw, dict) and isinstance(raw.get("sent"), dict) else {"sent": {}}
    except (OSError, ValueError):
        return {"sent": {}}


def write_state(path: Path, st: dict, today: date) -> None:
    keep = {k: v for k, v in st["sent"].items() if (_day(k.split(":")[1]) or today) >= today - timedelta(days=60)}
    tmp = Path(str(path) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump({"sent": keep}, fh)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def notifier_sender(notifier, click: str | None):
    def send(ev: dict) -> bool:
        return bool(notifier.send(ev["title"], ev["body"], click))
    return send


def week_before(cfg, conn, now: datetime) -> dict:
    """The background job's notice, a week before a free trial ends. The evening bill reminder covers the day before."""
    from . import hubdb, notifier, notify
    prefs = notify.prefs(conn)
    if not prefs["bill"]:
        return {}
    _, first, last = REMINDERS[0]
    rows = [r if prefs["names"] else {**r, "label": "A subscription"} for r in hubdb.rows(conn, "SELECT id, label, state, active, trial_state, trial_ends_on FROM bills WHERE trial_state='confirmed' AND active=1")
            if (ends := _day(r["trial_ends_on"])) and first <= (ends - now.date()).days <= last]
    nt = notifier.from_config(cfg, conn=conn) if rows else None
    if nt is None or nt.name == "none":
        return {}
    app = os.environ.get("MONEYHUB_APP_URL")
    return run(rows, cfg.data_dir, now, notifier_sender(nt, app.rstrip("/") + "/#/recurring" if app else None))


def run(rows: list[dict], data_dir: Path, now: datetime, send, dry_run: bool = False) -> dict:
    path = Path(data_dir) / STATE_FILE
    st = read_state(path)
    today = now.date()
    pending = due(rows, today, st["sent"])
    out = {"trials": sum(1 for r in rows if r.get("trial_state") == "confirmed" and r.get("state") == "confirmed"), "due": len(pending), "sent": 0,
           "failed": 0, "quiet": now.hour >= QUIET_FROM or now.hour < QUIET_UNTIL, "dry_run": dry_run}
    if dry_run or out["quiet"] or not pending:
        return out
    for ev in pending:
        st["sent"][ev["key"]] = now.replace(microsecond=0).isoformat()
        write_state(path, st, today)  # first, or a notice that cannot be recorded would go out again at every run
        ok = False
        try:
            ok = send(ev)
        finally:
            if not ok:
                del st["sent"][ev["key"]]
                write_state(path, st, today)
        out["sent" if ok else "failed"] += 1
    return out
