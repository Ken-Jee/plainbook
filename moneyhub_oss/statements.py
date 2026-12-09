from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from datetime import date
from pathlib import Path

from . import bills as billsmod, hubdb

SCHEMA_VERSIONS = (1,)
MAX_BYTES = 5 * 1024 * 1024
MIN_STORE_VERSION = 7
CHECK_PREFIX = "statement:"
NOT_TRACKED = "not_tracked"
DUE_WINDOW_DAYS = 7
AMOUNT_RANGE = (-10**8, 10**9)
_REF = re.compile(r"[0-9a-f]{32}")
_KEY = re.compile(r"[a-z0-9][a-z0-9._+-]{0,63}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


class Refused(Exception):
    pass


class StoreTooOld(SystemExit):
    pass


def read_file(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        raise Refused("not a regular file")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Refused("not a regular file")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise Refused("mode is not 0600")
        if st.st_uid != os.getuid():
            raise Refused("not owned by this user")
        if st.st_size > MAX_BYTES:
            raise Refused("over 5 MB")
        chunks, n = [], 0
        while n <= MAX_BYTES:
            b = os.read(fd, 65536)
            if not b:
                break
            chunks.append(b)
            n += len(b)
        if n > MAX_BYTES:
            raise Refused("over 5 MB")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _int(v, lo: int, hi: int, nullable: bool = True):
    if v is None and nullable:
        return True, None
    if type(v) is not int or not lo <= v <= hi:
        return False, None
    return True, v


def _date(v, nullable: bool = True):
    if v is None and nullable:
        return True, None
    if not isinstance(v, str) or not _DATE.fullmatch(v):
        return False, None
    try:
        return True, date.fromisoformat(v).isoformat()
    except ValueError:
        return False, None


def _row(obj: dict) -> dict | None:
    ref, key, label = obj.get("ref_hash"), obj.get("biller_key"), obj.get("label")
    if not isinstance(ref, str) or not _REF.fullmatch(ref):
        return None
    if not isinstance(key, str) or not _KEY.fullmatch(key):
        return None
    if not isinstance(label, str):
        return None
    label = " ".join(label.split())
    if not 1 <= len(label) <= 60 or any(ord(c) < 32 or 0x7F <= ord(c) < 0xA0 for c in label):
        return None
    ok, amount = _int(obj.get("amount_cents"), *AMOUNT_RANGE)
    if not ok or obj.get("amount_known") is not (amount is not None):
        return None
    ok, prior = _int(obj.get("prior_paid_cents"), 0, AMOUNT_RANGE[1])
    if not ok:
        return None
    dates = {}
    for k, nullable in (("statement_date", False), ("due_date", True), ("period_end", True)):
        ok, dates[k] = _date(obj.get(k), nullable)
        if not ok:
            return None
    return {"ref_hash": ref, "biller_key": key, "label": label, "amount_cents": amount, "prior_paid_cents": prior, **dates}


def parse(data: bytes) -> tuple[list[dict], int, int]:
    rows, lines, bad = [], 0, 0
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        lines += 1
        try:
            obj = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            bad += 1
            continue
        v = obj.get("v") if isinstance(obj, dict) else None
        if type(v) is not int or v not in SCHEMA_VERSIONS:
            raise Refused("unknown schema version")
        row = _row(obj)
        if row is None:
            bad += 1
            continue
        rows.append(row)
    return rows, lines, bad


def schema_version(conn: sqlite3.Connection) -> int | None:
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone():
        return None
    return conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]


def open_store(path: Path, readonly: bool = False) -> sqlite3.Connection:
    path = Path(path)
    if not path.is_file():
        raise StoreTooOld(f"moneyhub app store not found at {path}: start the server or run `python3 -m moneyhub_oss migrate` first")
    conn = sqlite3.connect(f"file:{path}?mode={'ro' if readonly else 'rw'}", uri=True, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    have = schema_version(conn)
    if (have or 0) < MIN_STORE_VERSION:
        conn.close()
        raise StoreTooOld(f"Plainbook app store is at schema v{have}, statements need v{MIN_STORE_VERSION}: "
                          "run `python3 -m moneyhub_oss migrate` (the deploy backs the store up first)")
    return conn


def import_file(conn: sqlite3.Connection, path: Path, dry_run: bool = False) -> dict:
    try:
        data = read_file(Path(path))
    except Refused as e:
        return {**_counts(dry_run), "file": "refused", "reason": str(e)}
    if data is None:
        return {**_counts(dry_run), "file": "missing"}
    return import_data(conn, data, dry_run)


def _counts(dry_run: bool) -> dict:
    return {"file": "ok", "lines": 0, "imported": 0, "already": 0, "malformed": 0, "new_billers": 0, "dry_run": bool(dry_run)}


def import_data(conn: sqlite3.Connection, data: bytes, dry_run: bool = False) -> dict:
    out = _counts(dry_run)
    try:
        rows, out["lines"], out["malformed"] = parse(data)
    except Refused as e:
        return {**out, "file": "refused", "reason": str(e)}
    known = {r[0] for r in conn.execute("SELECT ref_hash FROM bill_statements")}
    billers = {r[0] for r in conn.execute("SELECT DISTINCT biller_key FROM bill_statements")}
    fresh, seen = [], set()
    for r in rows:
        if r["ref_hash"] in known or r["ref_hash"] in seen:
            out["already"] += 1
            continue
        seen.add(r["ref_hash"])
        fresh.append(r)
    out["imported"] = len(fresh)
    out["new_billers"] = len({r["biller_key"] for r in fresh} - billers)
    if dry_run or not fresh:
        return out
    stamp = hubdb.now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        for r in fresh:
            conn.execute("INSERT OR IGNORE INTO bill_statements(biller_key, label, statement_date, period_end, amount_cents, due_date, "
                         "prior_paid_cents, ref_hash, imported_at) VALUES(?,?,?,?,?,?,?,?,?)",
                         (r["biller_key"], r["label"], r["statement_date"], r["period_end"], r["amount_cents"], r["due_date"],
                          r["prior_paid_cents"], r["ref_hash"], stamp))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return out


def load(conn: sqlite3.Connection) -> list[dict]:
    return hubdb.rows(conn, "SELECT id, biller_key, label, statement_date, period_end, amount_cents, due_date, prior_paid_cents "
                            "FROM bill_statements ORDER BY biller_key, id")


def not_tracked(conn: sqlite3.Connection) -> set[str]:
    return {r[0][len(CHECK_PREFIX):] for r in conn.execute("SELECT key FROM check_marks WHERE key LIKE ? AND action=?",
                                                           (CHECK_PREFIX + "%", NOT_TRACKED))}


def _period(s: dict) -> str:
    return s["due_date"] or s["period_end"] or s["statement_date"] or ""


def periods(rows: list[dict]) -> dict[str, list[dict]]:
    by: dict[str, list[dict]] = {}
    for s in rows:
        by.setdefault(s["biller_key"], []).append(s)
    out = {}
    for key, ss in by.items():
        ss = sorted(ss, key=lambda s: (s["statement_date"] or _period(s), s["id"]))
        groups: dict[str, list[dict]] = {}
        for s in ss:
            groups.setdefault(_period(s), []).append(s)
        ps = []
        for k, g in groups.items():
            ps.append({**g[-1], "period": k, "copies": len(g)})
        ps.sort(key=lambda p: (max(s["statement_date"] or p["period"] for s in groups[p["period"]]), p["id"]))
        for i, p in enumerate(ps):
            nxt = ps[i + 1] if i + 1 < len(ps) else None
            paid = None
            if nxt:
                paid = next((s["prior_paid_cents"] for s in groups[nxt["period"]] if (s["prior_paid_cents"] or 0) > 0), None)
            p["paid_cents"] = paid
        out[key] = ps
    return out


def money(cents: int) -> str:
    return ("−" if cents < 0 else "") + f"${abs(cents) / 100:,.2f}"


def short_date(iso: str) -> str:
    d = date.fromisoformat(iso)
    return f"{_MONTHS[d.month - 1]} {d.day}"


def _view(p: dict) -> dict:
    return {"amount_cents": p["amount_cents"], "due_date": p["due_date"], "period_end": p["period_end"],
            "statement_date": p["statement_date"], "portal": p["amount_cents"] is None, "paid_cents": p["paid_cents"]}


def line(p: dict) -> str:
    if p["amount_cents"] is None:
        return "statement ready, open the biller app"
    if p["amount_cents"] < 0:
        return "From statement: credit, nothing due"
    return f"From statement: {money(p['amount_cents'])}" + (f" due {short_date(p['due_date'])}" if p["due_date"] else "")


def attach(bill_rows: list[dict], rows: list[dict]) -> None:
    ps = periods(rows)
    for b in bill_rows:
        mine = ps.get(b.get("statement_key") or "")
        if not mine:
            b["statement"] = None
            continue
        cur, prev = mine[-1], (mine[-2] if len(mine) > 1 else None)
        b["statement"] = {**_view(cur), "prior": _view(prev) if prev else None, "count": len(mine),
                          "basis": "from the biller's statement; the bank data may not show it"}
        b["statement_line"] = line(cur)


def _due_period(bill: dict | None, day: date) -> dict | None:
    st = (bill or {}).get("statement")
    if not st:
        return None
    for p in (st, st.get("prior")):
        if not p or p["amount_cents"] is None or p["paid_cents"] is not None or not p["due_date"]:
            continue
        if abs((date.fromisoformat(p["due_date"]) - day).days) <= DUE_WINDOW_DAYS:
            return p
    return None


def amount_for(bill: dict | None, day: date) -> int | None:
    p = _due_period(bill, day)
    return p["amount_cents"] if p and p["amount_cents"] >= 0 else None


def credit_for(bill: dict | None, day: date) -> bool:
    p = _due_period(bill, day)
    if p:
        return p["amount_cents"] < 0
    st = (bill or {}).get("statement")
    if (not st or st["due_date"] or st["amount_cents"] is None or st["amount_cents"] >= 0 or st["paid_cents"] is not None
            or not (bill or {}).get("due_day")):
        return False
    from .engine import next_due
    return next_due(int(bill["due_day"]), date.fromisoformat(st["period_end"] or st["statement_date"])) == day


def _score(label: str, bill_label: str) -> int:
    a, b = billsmod._tokens(label), billsmod._tokens(bill_label)
    n = len(a & b)
    if not n:
        n = sum(1 for t in a for w in b if (w.startswith(t) or t.startswith(w)) and min(len(t), len(w)) >= 3)
    return n


def open_items(rows: list[dict], bill_rows: list[dict], answered_not_tracked: set[str]) -> list[dict]:
    mapped = {b["statement_key"] for b in bill_rows if b.get("statement_key")}
    free = [b for b in bill_rows if not b.get("statement_key")]
    items = []
    for key, ps in sorted(periods(rows).items()):
        if key in mapped or key in answered_not_tracked:
            continue
        cur = ps[-1]
        label = cur["label"]
        ranked = sorted(((_score(label, b["label"]), b) for b in free), key=lambda x: (-x[0], x[1]["label"].lower(), x[1]["id"]))
        top = [b for s, b in ranked if s > 0][:2]
        new = {"action": "new", "label": "Add it as a new bill"}
        options = [{"action": "map", "bill_id": b["id"], "label": b["label"]} for b in top] or [new]
        options.append({"action": NOT_TRACKED, "label": "Not a bill I track"})
        more = [{"action": "map", "bill_id": b["id"], "label": b["label"]} for s, b in ranked if b not in top] + ([new] if top else [])
        amt = cur["amount_cents"]
        items.append({"kind": "statement", "key": CHECK_PREFIX + key, "biller_key": key, "merchant": label, "cents": amt or 0,
                      "due_date": cur["due_date"], "portal": amt is None, "statements": len(ps),
                      "impact_cents": max(0, amt or 0) * 12,
                      "impact_basis": "yearly: the latest statement × 12" if amt is not None else "the statement's amount is unknown (open the biller app)",
                      "guess": {"action": "map", "bill_id": top[0]["id"], "label": top[0]["label"], "category": None, "confidence": None, "source": "name"} if top else None,
                      "options": options, "more": more, "question": f"Which bill is this? {label}?"})
    return items
