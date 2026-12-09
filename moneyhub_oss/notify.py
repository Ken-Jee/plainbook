from __future__ import annotations

import http.client
import json
import os
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import engine, hubdb, notifier as notifiermod, webpush

KINDS = ("bill", "unusual", "recap")
DEFAULT_PREFS = {"bill": True, "unusual": True, "recap": True, "amounts": True, "names": True,
                 "low_balance": False, "high_credit": False, "large_charge": False, "budget": False, "safe": False}
DEFAULT_LIMITS = {"accounts": {}, "large_charge_cents": 50000, "safe_cents": 10000, "budget_percent": 80}
CAP_PER_DAY = 3
QUIET_FROM, QUIET_UNTIL = 22, 7
BILL_FROM = 18
RECAP_WEEKDAY, RECAP_FROM = 6, 17
UNUSUAL_DAYS = 2
UNUSUAL_TTL = timedelta(hours=48)
RETRIES = 3
DROP_AFTER = 5
MAX_SUBSCRIPTIONS = 6
MARKER = "push-request"
TEST_COOLDOWN = timedelta(minutes=2)
PRIORITY = {"test": 0, "bill": 1}
PUBLIC_FILE = "vapid-public.txt"
MINUS = "−"


def prefs(conn) -> dict:
    raw = hubdb.get_setting(conn, "push.prefs")
    try:
        stored = json.loads(raw) if raw else {}
    except ValueError:
        stored = {}
    return {**{k: bool(stored.get(k, v)) for k, v in DEFAULT_PREFS.items()}, **{k: stored.get(k, v) for k, v in DEFAULT_LIMITS.items()}}


def _cents(v) -> bool:
    return type(v) is int and 0 <= v <= 1_000_000_000_000


def _valid_limit(k: str, v) -> bool:
    if k in ("large_charge_cents", "safe_cents"):
        return _cents(v)
    if k == "budget_percent":
        return type(v) is int and 1 <= v <= 99
    if k == "accounts":
        return isinstance(v, dict) and len(v) <= 200 and all(
            0 < len(aid) <= 200 and isinstance(t, dict) and len(t) <= 2
            and all(n in ("low_balance_cents", "high_credit_cents") and _cents(c) for n, c in t.items())
            for aid, t in v.items())
    return False


def set_prefs(conn, changes: dict) -> dict:
    cur = prefs(conn)
    for k, v in changes.items():
        if k in DEFAULT_PREFS and not isinstance(v, bool):
            raise ValueError(f"{k}: a true/false switch")
        if k not in DEFAULT_PREFS and not _valid_limit(k, v):
            raise ValueError(f"{k}: invalid alert preference")
        cur[k] = v
    hubdb.set_setting(conn, "push.prefs", json.dumps(cur))
    return cur


def public_key(data_dir: Path) -> str | None:
    try:
        s = (Path(data_dir) / PUBLIC_FILE).read_text().strip()
    except OSError:
        return None
    return s if webpush.valid_public_key(s) else None


def write_public_key(data_dir: Path, pub: str) -> None:
    p = Path(data_dir) / PUBLIC_FILE
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(pub + "\n")


def money(cents: int) -> str:
    return (MINUS if cents < 0 else "") + engine._fmt(abs(cents))


def _names(items: list[dict]) -> str:
    names = [i["merchant"] for i in items]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def compose_bill(home: dict) -> dict | None:
    tm = home.get("tomorrow") or {}
    bills = tm.get("bills") or []
    if not bills:
        return None
    parts = []
    for b in bills[:3]:
        tags = (["varies"] if b["variable"] else []) + (["estimate, from your list"] if b["estimate"] else []) \
            + (["from the statement"] if b.get("statement") else []) + (["on your card"] if b["card"] else [])
        parts.append(f"{b['merchant']} {'~' if b['variable'] or b['estimate'] else ''}{money(b['amount_cents'])}" + (f" ({', '.join(tags)})" if tags else ""))
    more = f" and {len(bills) - 3} more" if len(bills) > 3 else ""
    cash = f"Cash after: {money(tm['cash_after_cents'])}" + (" (estimate)" if tm["estimate"] else "") + "."
    n = len(bills)
    return {"title": "Bill tomorrow" if n == 1 else f"{n} bills tomorrow",
            "body": "; ".join(parts) + more + ". " + cash,
            "body_private": f"{_names(bills[:3])}{more} {'comes' if n == 1 else 'come'} out tomorrow. Tap to see the cash after {'it' if n == 1 else 'them'}.",
            "url": "#/home?sheet=how-safe",
            "figures": {"date": tm["date"], "amounts": [b["amount_cents"] for b in bills], "cash_after_cents": tm["cash_after_cents"]}}


def compose_unusual(u: dict, category_label: str, needs_confirm: bool) -> dict:
    out = -u["amount_cents"]
    pend = " (pending)" if u["pending"] else ""
    if u["why"] == "share":
        why = f"more than half of a typical month of {category_label} ({money(u['typical_cents'])})."
    else:
        why = f"{category_label}."
    tap = "Tap to confirm its category." if needs_confirm else "Tap to see it."
    url = "#/checks" if needs_confirm else f"#/activity?merchant={quote(u['merchant_key'], safe='')}&txn={quote(u['id'], safe='')}"
    return {"title": "Unusual charge", "body": f"{money(out)} at {u['merchant']}{pend}: {why} {tap}",
            "body_private": f"A larger-than-usual charge at {u['merchant']}{pend}. {tap}", "url": url,
            "figures": {"id": u["id"], "amount_cents": u["amount_cents"], "typical_cents": u["typical_cents"], "category": u["category"]}}


def compose_recap(home: dict) -> dict:
    wk, m, n = home["week"], home["month"], home["checks_count"]
    month_name = date.fromisoformat(m["month"] + "-01").strftime("%B")
    s = f"This week {money(wk['spent_cents'])} spent."
    if m["projection_cents"] and m["typical_cents"] and m["day"] >= 5:
        s += f" {month_name} on pace for ~{money(m['projection_cents'])} vs typical {money(m['typical_cents'])} (estimate)."
    elif m["typical_cents"]:
        s += f" {month_name} so far {money(m['spent_cents'])} vs typical {money(m['typical_cents'])}."
    else:
        s += f" {month_name} so far {money(m['spent_cents'])}."
    tail = ""
    if n:
        tail += f" {n} thing{'s' if n > 1 else ''} to confirm."
    return {"title": "Your week", "body": s + tail,
            "body_private": "Your week in Plainbook: spending and the month's pace." + tail,
            "url": f"#/activity?from={wk['from']}&to={wk['to']}",
            "figures": {"week_cents": wk["spent_cents"], "projection_cents": m["projection_cents"], "typical_cents": m["typical_cents"],
                        "spent_cents": m["spent_cents"], "checks": n}}


TEST = {"title": "Notifications work", "body": "This is a test from Plainbook. Bill reminders arrive around 7 pm the evening before; your weekly recap arrives Sunday around 6 pm.",
        "url": "#/home"}


def _utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def quiet(now: datetime) -> bool:
    return now.hour >= QUIET_FROM or now.hour < QUIET_UNTIL


def _at(now: datetime, hour: int) -> datetime:
    return datetime.combine(now.date(), dtime(hour), tzinfo=now.tzinfo)


def _queue(conn, key: str, kind: str, ev: dict, now: datetime, expires: datetime) -> int:
    cur = conn.execute("INSERT OR IGNORE INTO push_events(key, kind, title, body, body_private, url, created_at, not_before, expires_at) "
                       "VALUES(?,?,?,?,?,?,?,?,?)", (key, kind, ev["title"], ev["body"], ev.get("body_private") or ev["body"], ev["url"],
                                                     _utc(now), _utc(now), _utc(expires)))
    return cur.rowcount


def take_marker(data_dir: Path) -> bool:
    try:
        (Path(data_dir) / MARKER).unlink()
        return True
    except FileNotFoundError:
        return False


def queue(hub, now: datetime, notifier_name: str | None = None) -> dict:
    conn = hub.hub
    name = notifier_name or hub.cfg.notifier
    out = {"queued": 0, "subscriptions": conn.execute("SELECT count(*) FROM push_subscriptions").fetchone()[0]}
    has_target = out["subscriptions"] > 0 if name == "webpush" else name == "webhook"
    if take_marker(hub.cfg.data_dir) and has_target:
        out["queued"] += _queue(conn, f"test:{_utc(now)}", "test", TEST, now, now + timedelta(minutes=30))
    if not has_target:
        return out
    p = prefs(conn)
    d = hub.data()
    if p["unusual"]:
        checks = {i["key"] for i in hub.checks()["items"]}
        for u in hub.unusual(d, (d["as_of"] - timedelta(days=UNUSUAL_DAYS)).isoformat()):
            ev = compose_unusual(u, d["tax"].label(u["category"]), f"merchant:{u['merchant_key']}" in checks)
            out["queued"] += _queue(conn, f"unusual:{u['event_id']}", "unusual", ev, now, now + UNUSUAL_TTL)
    today = now.date() == d["as_of"]
    evening = today and BILL_FROM <= now.hour < QUIET_FROM
    sunday = today and now.weekday() == RECAP_WEEKDAY and RECAP_FROM <= now.hour < QUIET_FROM
    if (p["bill"] and evening) or (p["recap"] and sunday):
        home = hub.home()
        if p["bill"] and evening:
            ev = compose_bill(home)
            if ev:
                out["queued"] += _queue(conn, f"bill:{home['tomorrow']['date']}", "bill", ev, now, _at(now, QUIET_FROM))
        if p["recap"] and sunday:
            y, w, _ = now.date().isocalendar()
            out["queued"] += _queue(conn, f"recap:{y}-W{w:02d}", "recap", compose_recap(home), now, _at(now, QUIET_FROM))
    return out


def _payload(ev: dict, amounts: bool, now: datetime) -> dict:
    return {"title": ev["title"], "body": ev["body"] if amounts else ev["body_private"], "url": ev["url"], "tag": ev["kind"], "ts": _utc(now)}


def deliver(hub, now: datetime, key: str | None = None, transport=None, subject: str | None = None, notifier=None) -> dict:
    conn = hub.hub
    out = {"sent": 0, "held": 0, "expired": 0, "dropped": 0, "failed": 0, "status": "ok"}
    out["expired"] = conn.execute("UPDATE push_events SET state='expired' WHERE state='queued' AND expires_at <= ?", (_utc(now),)).rowcount
    due = hubdb.rows(conn, "SELECT rowid AS n, * FROM push_events WHERE state='queued' AND not_before <= ?", (_utc(now),))
    due.sort(key=lambda e: (PRIORITY.get(e["kind"], 9), e["expires_at"], e["n"]))
    if not due:
        return out
    try:
        notifier = notifier or notifiermod.from_config(hub.cfg, conn=conn, key=key, transport=transport, subject=subject)
    except notifiermod.NotifierError as e:
        out.update(status=str(e), held=len(due))
        return out
    if notifier.name == "none":
        out.update(status="no notifier configured (set MONEYHUB_NOTIFIER)", held=len(due))
        return out
    if notifier.name == "webpush":
        problem = notifier.prepare(hub.cfg.data_dir, out)
        if problem:
            out.update(status=problem, held=len(due))
            return out
    p = prefs(conn)
    midnight = datetime.combine(now.date(), dtime(0), tzinfo=now.tzinfo)
    sent_today = conn.execute("SELECT count(*) FROM push_events WHERE state='sent' AND kind != 'test' AND sent_at >= ?", (_utc(midnight),)).fetchone()[0]
    room = CAP_PER_DAY - sent_today
    for ev in due:
        if ev["kind"] != "test":
            if quiet(now):
                out["held"] += 1
                continue
            if not p.get(ev["kind"], False):
                conn.execute("UPDATE push_events SET state='off' WHERE key=?", (ev["key"],))
                continue
            if room <= 0:
                out["held"] += 1
                continue
        if notifier.name == "webpush" and not notifier.has_devices():
            conn.execute("UPDATE push_events SET state='no-device' WHERE key=?", (ev["key"],))
            continue
        ttl = max(60, min(webpush.TTL_S, int((datetime.fromisoformat(ev["expires_at"]) - now).total_seconds())))
        pl = _payload(ev, p["amounts"], now)
        delivered = notifier.send(pl["title"], pl["body"], pl["url"], tag=pl["tag"], ts=pl["ts"], topic=ev["kind"], ttl=ttl, now=now)
        retry = bool(getattr(notifier, "retry", False))
        out["dropped"] += getattr(notifier, "dropped", 0)
        if delivered:
            conn.execute("UPDATE push_events SET state='sent', sent_at=?, attempts=attempts+1 WHERE key=?", (_utc(now), ev["key"]))
            out["sent"] += 1
            if ev["kind"] != "test":
                room -= 1
        elif retry and ev["attempts"] + 1 < RETRIES:
            conn.execute("UPDATE push_events SET attempts=attempts+1 WHERE key=?", (ev["key"],))
            out["held"] += 1
        else:
            conn.execute("UPDATE push_events SET state='failed', attempts=attempts+1 WHERE key=?", (ev["key"],))
            out["failed"] += 1
    return out


def run(hub, now: datetime | None = None, key: str | None = None, transport=None, subject: str | None = None,
        phase: str = "all", notifier=None) -> dict:
    now = now or datetime.now().astimezone()
    res: dict = {"at": _utc(now)}
    try:
        if phase in ("all", "queue"):
            res.update(queue(hub, now, notifier.name if notifier else None))
        if phase in ("all", "deliver"):
            res.update(deliver(hub, now, key, transport, subject, notifier))
        res["due"] = hub.hub.execute("SELECT count(*) FROM push_events WHERE state='queued' AND not_before <= ?", (_utc(now),)).fetchone()[0]
    except Exception as e:
        res["status"] = f"error: {type(e).__name__}"
        raise
    finally:
        if phase == "deliver":
            try:
                prev = json.loads(hubdb.get_setting(hub.hub, "push.last_run") or "{}")
            except ValueError:
                prev = {}
            if prev.get("at") and abs((datetime.fromisoformat(prev["at"]) - now).total_seconds()) < 600:
                res = {**prev, **res}
        hubdb.set_setting(hub.hub, "push.last_run", json.dumps(res))
    return res


def status(conn, data_dir: Path) -> dict:
    pub = public_key(data_dir)
    raw = hubdb.get_setting(conn, "push.last_run")
    try:
        last = json.loads(raw) if raw else None
    except ValueError:
        last = None
    devices = hubdb.rows(conn, "SELECT endpoint, device, created_at, last_ok_at, last_status FROM push_subscriptions ORDER BY id")
    for dev in devices:
        dev["service"] = urlsplit(dev["endpoint"]).hostname or ""
    now = datetime.now(timezone.utc)
    midnight = datetime.combine(datetime.now().astimezone().date(), dtime(0)).astimezone()
    return {"ready": pub is not None, "public_key": pub,
            "reason": None if pub else "The server has no push key yet: run `plainbook push-key --write-public` once, with MONEYHUB_VAPID_KEY set.",
            "prefs": prefs(conn), "devices": devices, "last_run": last,
            "queued": conn.execute("SELECT count(*) FROM push_events WHERE state='queued' AND expires_at > ?", (_utc(now),)).fetchone()[0],
            "sent_today": conn.execute("SELECT count(*) FROM push_events WHERE state='sent' AND kind != 'test' AND sent_at >= ?", (_utc(midnight),)).fetchone()[0],
            "cap": CAP_PER_DAY, "quiet": f"{QUIET_FROM:02d}:00–{QUIET_UNTIL:02d}:00", "test_requested": (data_dir / MARKER).exists()}
