from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import date

from .. import engine, hubdb

WINDOW = (-1, 5)
TWIN_DAYS = 1
MAX_PARTS = 12
MAX_ASK = 3
STORE_MAP = "receipts.store_merchants"
LIVE = ("linked", "pending_hint")
COUNTING = ("decoded", "linked", "pending_hint", "asked", "unmatched")


def view(conn: sqlite3.Connection, raw: list[dict], tax) -> dict[str, dict]:
    merchants = {r["merchant_key"]: r for r in hubdb.rows(conn, "SELECT * FROM merchants")}
    overrides = {r["transaction_id"]: r for r in hubdb.rows(conn, "SELECT * FROM txn_overrides")}
    rules = hubdb.rows(conn, "SELECT * FROM rules ORDER BY id")
    return {t["transaction_id"]: t for t in engine.apply_overlays(raw, merchants, overrides, rules, tax)}


def bank_view(conn: sqlite3.Connection, money_db, tax) -> dict[str, dict]:
    from ..source import MoneySource
    src = MoneySource(money_db)
    try:
        raw = src.transactions()
    finally:
        src.close()
    return view(conn, raw, tax)


def day(t: dict) -> str:
    return (t.get("authorized_date") or t["date"])[:10]


def snapshot(t: dict) -> dict:
    return {"account_id": t["account_id"], "amount_cents": t["amount_cents"], "date": day(t), "merchant_key": t["merchant_key"]}


def letters(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def known_store(store: str | None) -> bool:
    k = letters(store)
    return len(k) >= 3 and k != "generic"


def learned(conn: sqlite3.Connection) -> dict[str, list[str]]:
    try:
        v = json.loads(hubdb.get_setting(conn, STORE_MAP) or "{}")
    except ValueError:
        return {}
    return v if isinstance(v, dict) else {}


def store_match(store: str | None, t: dict, learned_map: dict) -> bool:
    s = letters(store)
    if not known_store(store):
        return False
    if t["merchant_key"] in (learned_map.get(s) or ()):
        return True
    for text in (t.get("merchant_key"), t.get("merchant"), t.get("merchant_name")):
        w = re.findall(r"[a-z0-9]+", (text or "").lower())
        for i in range(len(w)):
            acc = ""
            for j in range(i, len(w)):
                acc += w[j]
                if acc == s:
                    return True
                if len(acc) >= len(s):
                    break
    return False


def learn(conn: sqlite3.Connection, store: str | None, merchant_key: str) -> bool:
    s = letters(store)
    if not known_store(store):
        return False
    m = learned(conn)
    have = list(m.get(s) or [])
    if merchant_key in have:
        return False
    m[s] = sorted(have + [merchant_key])
    hubdb.set_setting(conn, STORE_MAP, json.dumps(m, sort_keys=True))
    return True


def receipt_counts(r: dict) -> bool:
    return engine.receipt_counts(r)


def _loads(raw) -> dict:
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def side(conn: sqlite3.Connection) -> dict:
    recs = {}
    for r in hubdb.rows(conn, "SELECT r.id, r.status, r.identity_key, r.duplicate_of, r.total_cents, r.checks, "
                             "(SELECT sum(coalesce(i.line_cents,0) - i.discount_cents + i.tax_cents) FROM receipt_items i WHERE i.receipt_id=r.id) AS lines_cents "
                             "FROM receipts r"):
        m = (_loads(r.pop("checks")) or {}).get("match")
        recs[r["id"]] = {**r, "kept": bool(isinstance(m, dict) and m.get("kept")), "aliases": []}
    for a in hubdb.rows(conn, "SELECT receipt_id, alias FROM receipt_aliases"):
        if a["receipt_id"] in recs:
            recs[a["receipt_id"]]["aliases"].append(a["alias"])
    links = hubdb.rows(conn, "SELECT receipt_id, transaction_id, state, category FROM receipt_links ORDER BY receipt_id, transaction_id")
    return {"receipts": recs, "links": links}


def match_info(r: dict) -> dict | None:
    m = _loads(r.get("checks")).get("match")
    return m if isinstance(m, dict) else None


def lines_total(conn: sqlite3.Connection, rid: int) -> int:
    return conn.execute("SELECT coalesce(sum(coalesce(line_cents,0) - discount_cents + tax_cents), 0) FROM receipt_items WHERE receipt_id=?",
                        (rid,)).fetchone()[0]


def fold(parts: dict[str, int], tax) -> list[tuple[str, int]]:
    cur = dict(parts)
    guard = 0
    while len(cur) > MAX_PARTS:
        guard += 1
        small = min(cur, key=lambda c: (cur[c], c))
        v = cur.pop(small)
        parent = (tax.nodes.get(small) or {}).get("parent_id")
        target = tax.normalise(parent) if parent and guard < 1000 else max(cur, key=lambda c: (cur[c], c))
        cur[target] = cur.get(target, 0) + v
    return sorted(cur.items(), key=lambda kv: (-kv[1], kv[0]))


def parts(conn: sqlite3.Connection, rid: int, base_cat: str, tax, net: bool = False) -> list[tuple[str, int]] | None:
    sums: dict[str, int] = {}
    for it in hubdb.rows(conn, "SELECT category, line_cents, discount_cents, tax_cents FROM receipt_items WHERE receipt_id=? ORDER BY line", (rid,)):
        cat = tax.normalise(it["category"]) if it["category"] else tax.normalise(base_cat)
        sums[cat] = sums.get(cat, 0) + int(it["line_cents"] or 0) - int(it["discount_cents"] or 0) + int(it["tax_cents"] or 0)
    if any(v < 0 for v in sums.values()):
        if not net or sum(sums.values()) <= 0:
            return None
        while any(v < 0 for v in sums.values()):
            neg = min(sums, key=lambda c: (sums[c], c))
            big = max(sums, key=lambda c: (sums[c], c))
            sums[big] += sums.pop(neg)
    return fold({c: v for c, v in sums.items() if v > 0}, tax)


def user_edit(conn: sqlite3.Connection, tid: str) -> tuple[str | None, str | None]:
    if conn.execute("SELECT 1 FROM txn_splits WHERE transaction_id=? AND source != 'receipt' LIMIT 1", (tid,)).fetchone():
        return "split", None
    row = conn.execute("SELECT category FROM txn_overrides WHERE transaction_id=?", (tid,)).fetchone()
    if row and row[0]:
        return "category", row[0]
    return None, None


def claimed(conn: sqlite3.Connection, rid: int) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT l.transaction_id FROM receipt_links l JOIN receipts r ON r.id=l.receipt_id WHERE l.state IN ('linked','pending_hint') "
        "AND l.receipt_id != ? AND r.status NOT IN ('deleted','duplicate') AND NOT (r.status='asked' AND r.duplicate_of IS NOT NULL)", (rid,))}


def rejected(conn: sqlite3.Connection, rid: int) -> set[str]:
    return {r[0] for r in conn.execute("SELECT transaction_id FROM receipt_links WHERE receipt_id=? AND state='rejected'", (rid,))}


def candidates(r: dict, bank: dict[str, dict], skip: set[str], learned_map: dict) -> list[tuple[dict, bool]]:
    total = r.get("total_cents")
    if not total or total <= 0 or not r.get("purchased_at"):
        return []
    try:
        rd = date.fromisoformat(r["purchased_at"][:10])
    except ValueError:
        return []
    intake = _loads(r.get("checks")).get("intake")
    currency = intake.get("currency") if isinstance(intake, dict) else None
    known = known_store(r.get("store"))
    out = []
    for tid, t in bank.items():
        if currency and (t.get("currency") or "USD").upper() != currency.upper():
            continue
        if t["amount_cents"] != -total or tid in skip:
            continue
        try:
            diff = (date.fromisoformat(day(t)) - rd).days
        except ValueError:
            continue
        if not WINDOW[0] <= diff <= WINDOW[1]:
            continue
        strong = store_match(r.get("store"), t, learned_map)
        if known and not strong:
            continue
        out.append((t, strong, abs(diff)))
    out.sort(key=lambda c: (bool(c[0]["pending"]), not c[1], c[2], day(c[0]), c[0]["transaction_id"]))
    return [(t, s) for t, s, _ in out]


def want_linked(conn: sqlite3.Connection, r: dict, t: dict, tax, match: dict | None = None) -> dict | None:
    p = parts(conn, r["id"], t["category"], tax, net=bool((match or {}).get("netted")))
    if p is None or sum(v for _, v in p) != abs(t["amount_cents"]) or not p:
        return None
    tid = t["transaction_id"]
    if len(p) == 1:
        return {"status": "linked", "rows": {tid: ("linked", p[0][0], t)}, "parts": [], "match": match}
    return {"status": "linked", "rows": {tid: ("linked", None, t)}, "match": match,
            "parts": [(tid, k, cat, cents) for k, (cat, cents) in enumerate(p, 1)]}


def want_asked(cands: list[dict], match: dict) -> dict:
    return {"status": "asked", "rows": {t["transaction_id"]: ("asked", None, t) for t in cands[:MAX_ASK]}, "parts": [],
            "match": {**match, "candidates": [t["transaction_id"] for t in cands[:MAX_ASK]]}}


def want_single(conn: sqlite3.Connection, r: dict, t: dict, tax, extra: dict | None = None) -> dict | None:
    w = want_linked(conn, r, t, tax, extra)
    if w is None:
        return None
    kind, cat = user_edit(conn, t["transaction_id"])
    one = next((v[1] for v in w["rows"].values()), None)
    if kind == "category" and one is not None and tax.normalise(cat) == one:
        kind = None
    if kind:
        return want_asked([t], {**(extra or {}), "reason": f"user_{kind}"})
    if extra:
        w["match"] = extra
    return w


def current(conn: sqlite3.Connection, rid: int) -> dict:
    r = dict(conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone())
    rows = {x["transaction_id"]: x for x in hubdb.rows(conn, "SELECT * FROM receipt_links WHERE receipt_id=? AND state != 'rejected'", (rid,))}
    p = [tuple(x) for x in conn.execute("SELECT transaction_id, part, category, amount_cents FROM txn_splits WHERE receipt_id=? AND source='receipt' "
                                        "ORDER BY transaction_id, part", (rid,))]
    return {"r": r, "rows": rows, "parts": p}


def settle(conn: sqlite3.Connection, rid: int, want: dict, stamp: str | None = None) -> bool:
    cur = current(conn, rid)
    r = cur["r"]
    chk = _loads(r.get("checks"))
    same = ({k: (v["state"], v["category"]) for k, v in cur["rows"].items()} == {k: (v[0], v[1]) for k, v in want["rows"].items()}
            and cur["parts"] == [tuple(x) for x in want["parts"]] and r["status"] == want["status"] and chk.get("match") == want.get("match"))
    if same:
        return False
    stamp = stamp or hubdb.now()
    for tid in cur["rows"]:
        if tid not in want["rows"]:
            conn.execute("DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?", (rid, tid))
    for tid, (state, cat, t) in want["rows"].items():
        old = cur["rows"].get(tid)
        if old and (old["state"], old["category"]) == (state, cat):
            continue
        if old:
            conn.execute("UPDATE receipt_links SET state=?, category=?, updated_at=? WHERE receipt_id=? AND transaction_id=?", (state, cat, stamp, rid, tid))
        else:
            s = snapshot(t)
            conn.execute("DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?", (rid, tid))
            conn.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, category, created_at, updated_at, snap_account_id, "
                         "snap_amount_cents, snap_date, snap_merchant_key) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (rid, tid, state, cat, stamp, stamp, s["account_id"], s["amount_cents"], s["date"], s["merchant_key"]))
    if cur["parts"] != [tuple(x) for x in want["parts"]]:
        conn.execute("DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt'", (rid,))
        for tid, part, cat, cents in want["parts"]:
            conn.execute("INSERT INTO txn_splits(transaction_id, part, category, amount_cents, created_at, source, receipt_id) VALUES(?,?,?,?,?,?,?)",
                         (tid, part, cat, cents, stamp, "receipt", rid))
    if (chk.get("match") or {}).get("reason") != (want.get("match") or {}).get("reason"):
        conn.execute("DELETE FROM check_marks WHERE key=? AND action='later'", (f"match:{rid}",))
    if want.get("match") is None:
        chk.pop("match", None)
    else:
        chk["match"] = want["match"]
    conn.execute("UPDATE receipts SET status=?, checks=?, updated_at=? WHERE id=?", (want["status"], json.dumps(chk), stamp, rid))
    return True


NOTHING = {"status": "decoded", "rows": {}, "parts": [], "match": None}


def match_one(conn: sqlite3.Connection, r: dict, bank: dict[str, dict], tax, learned_map: dict) -> str:
    rid = r["id"]
    links = hubdb.rows(conn, "SELECT * FROM receipt_links WHERE receipt_id=?", (rid,))
    if any(ln["transaction_id"] not in bank for ln in links):
        return "twin"
    m = match_info(r)
    live = [ln for ln in links if ln["state"] == "linked"]
    if live:
        if (m or {}).get("kept"):
            return "linked"
        t = bank[live[0]["transaction_id"]]
        w = want_linked(conn, r, t, tax, m)
        if w is not None:
            settle(conn, rid, w)
        return "linked"
    hint = next((ln for ln in links if ln["state"] == "pending_hint"), None)
    if hint and (m or {}).get("by") == "user":
        t = bank[hint["transaction_id"]]
        if t["pending"]:
            return "pending_hint"
        if t["amount_cents"] != -(r["total_cents"] or 0):
            settle(conn, rid, want_asked([t], {"by": "user", "reason": "amount"}))
            return "asked"
        want = want_single(conn, r, t, tax, {k: v for k, v in m.items() if k in ("by", "netted")})
        settle(conn, rid, want or want_asked([t], {"by": "user", "reason": "lines"}))
        return "linked" if want and want["status"] == "linked" else "asked"
    if (m or {}).get("by") == "user" and m.get("reason") == "amount":
        asked = next((ln for ln in links if ln["state"] == "asked"), None)
        t = bank.get(asked["transaction_id"]) if asked else None
        if t and not t["pending"] and t["amount_cents"] == -(r["total_cents"] or 0):
            want = want_single(conn, r, t, tax, {"by": "user"})
            settle(conn, rid, want or want_asked([t], {"by": "user", "reason": "lines"}))
            return want["status"] if want else "asked"
        if t:
            return "asked"
    if lines_total(conn, rid) != r["total_cents"]:
        return "unbalanced"
    if m and m.get("reason") == "twin_lost" and m.get("by") == "user":
        cs = [t for t, _ in candidates(r, bank, rejected(conn, rid) | claimed(conn, rid), learned_map)]
        settle(conn, rid, want_asked(cs, {k: v for k, v in m.items() if k != "candidates"}))
        return "asked"
    cands = candidates(r, bank, rejected(conn, rid) | claimed(conn, rid), learned_map)
    posted = [t for t, _ in cands if not t["pending"]]
    carry = {"pending": m["pending"]} if m and m.get("pending") else {}
    want = None
    if len(cands) == 1 and cands[0][1] and posted:
        want = want_single(conn, r, cands[0][0], tax, carry or None)
        if want is None:
            want = want_asked([cands[0][0]], {**carry, "reason": "lines"})
    elif not posted and len(cands) == 1 and cands[0][1]:
        t = cands[0][0]
        want = {"status": "pending_hint", "rows": {t["transaction_id"]: ("pending_hint", None, t)}, "parts": [], "match": None}
    elif cands:
        want = want_asked([t for t, _ in cands], {**carry, "reason": "several" if any(s for _, s in cands) else "store_unknown"})
    elif m and m.get("reason") == "twin_lost":
        want = {"status": "asked", "rows": {}, "parts": [], "match": {**m, "candidates": []}}
    else:
        want = {**NOTHING, "status": "unmatched"} if r["status"] == "unmatched" else NOTHING
    settle(conn, rid, want)
    return want["status"]


def twins(conn: sqlite3.Connection, bank: dict[str, dict], tax, counts: Counter) -> None:
    for ln in hubdb.rows(conn, "SELECT * FROM receipt_links ORDER BY receipt_id, transaction_id"):
        tid, rid = ln["transaction_id"], ln["receipt_id"]
        if tid in bank:
            continue
        r = dict(conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone() or {})
        hits = [t for t in bank.values() if t.get("pending_transaction_id") == tid and not t["pending"]]
        if not hits and ln["snap_date"]:
            try:
                sd = date.fromisoformat(ln["snap_date"])
            except ValueError:
                sd = None
            hits = [t for t in bank.values() if not t["pending"] and sd and t["account_id"] == ln["snap_account_id"]
                    and t["amount_cents"] == ln["snap_amount_cents"] and t["merchant_key"] == ln["snap_merchant_key"]
                    and abs((date.fromisoformat(day(t)) - sd).days) <= TWIN_DAYS]
        hits.sort(key=lambda t: t["transaction_id"])
        if ln["state"] == "rejected":
            have = conn.execute("SELECT 1 FROM receipt_links WHERE receipt_id=? AND transaction_id=?", (rid, hits[0]["transaction_id"])).fetchone() if len(hits) == 1 else True
            if not have:
                conn.execute("UPDATE receipt_links SET transaction_id=?, updated_at=? WHERE receipt_id=? AND transaction_id=?",
                             (hits[0]["transaction_id"], hubdb.now(), rid, tid))
                counts["rejection_moved"] += 1
            else:
                conn.execute("DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?", (rid, tid))
                counts["rejection_dropped"] += 1
            continue
        if ln["state"] == "pending_hint" and r and receipt_counts(r):
            skip = rejected(conn, rid) | claimed(conn, rid)
            hits = [t for t in hits if t["transaction_id"] not in skip]
            pend = {"account_id": ln["snap_account_id"], "amount_cents": ln["snap_amount_cents"], "date": ln["snap_date"],
                    "merchant_key": ln["snap_merchant_key"]}
            conn.execute("DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?", (rid, tid))
            mine = {k: v for k, v in (match_info(r) or {}).items() if k in ("by", "netted")}
            want = want_single(conn, r, hits[0], tax, mine or None) if len(hits) == 1 else None
            if want is None:
                want = want_asked(hits, {**({"by": "user"} if mine.get("by") == "user" else {}), "reason": "twin_lost", "pending": pend})
                counts["twin_asked"] += 1
            else:
                counts["twin_moved"] += 1
            settle(conn, rid, want)
            continue
        conn.execute("DELETE FROM receipt_links WHERE receipt_id=? AND transaction_id=?", (rid, tid))
        conn.execute("DELETE FROM txn_splits WHERE receipt_id=? AND source='receipt' AND transaction_id=?", (rid, tid))
        if r and r.get("status") in LIVE + ("asked",) and receipt_counts(r):
            m = match_info(r)
            left = conn.execute("SELECT count(*) FROM receipt_links WHERE receipt_id=? AND state != 'rejected'", (rid,)).fetchone()[0]
            if not left and (m or {}).get("by") == "user" and m.get("reason") != "twin_lost":
                pend = {"account_id": ln["snap_account_id"], "amount_cents": ln["snap_amount_cents"], "date": ln["snap_date"],
                        "merchant_key": ln["snap_merchant_key"]}
                settle(conn, rid, want_asked([], {"by": "user", "reason": "twin_lost", "pending": pend}))
            elif not left and not (m and m.get("reason") == "twin_lost"):
                settle(conn, rid, NOTHING)
        counts["vanished_dropped"] += 1


def run(conn: sqlite3.Connection, bank: dict[str, dict], tax, receipt_ids=None, find_twins: bool = True) -> dict:
    counts: Counter = Counter()
    if find_twins:
        twins(conn, bank, tax, counts)
    learned_map = learned(conn)
    q = ",".join("?" * len(COUNTING))
    for r in hubdb.rows(conn, f"SELECT * FROM receipts WHERE status IN ({q}) ORDER BY id", COUNTING):
        if receipt_ids is not None and r["id"] not in receipt_ids:
            continue
        if not receipt_counts(r):
            counts["same_as_question"] += 1
            continue
        counts[match_one(conn, r, bank, tax, learned_map)] += 1
    return dict(sorted(counts.items()))


def _bank_ids(money_db) -> set[str]:
    from ..source import MoneySource
    ms = MoneySource(money_db)
    try:
        return ms.transaction_ids()
    finally:
        ms.close()


def verified_pass(conn: sqlite3.Connection, money_db, tax, **kw) -> dict:
    counts: dict = {}
    for attempt in (1, 2):
        bank = bank_view(conn, money_db, tax)
        conn.execute("SAVEPOINT match_pass")
        try:
            counts = run(conn, bank, tax, **kw)
            gone = set(bank) - _bank_ids(money_db)
        except BaseException:
            conn.execute("ROLLBACK TO match_pass")
            conn.execute("RELEASE match_pass")
            raise
        named = {r[0] for r in conn.execute("SELECT transaction_id FROM receipt_links")} | \
            {r[0] for r in conn.execute("SELECT transaction_id FROM txn_splits WHERE source='receipt'")}
        if not gone & named or attempt == 2:
            conn.execute("RELEASE match_pass")
            return {**counts, **({"stale_view": 1} if gone & named else {})}
        conn.execute("ROLLBACK TO match_pass")
        conn.execute("RELEASE match_pass")
    return counts


def after_decode(conn: sqlite3.Connection, rid: int, money_db) -> None:
    status = conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0]
    if status not in COUNTING or money_db is None:
        return
    tax = hubdb.load_taxonomy(conn)
    try:
        verified_pass(conn, money_db, tax, receipt_ids={rid}, find_twins=False)
    except (sqlite3.Error, OSError):
        return


def run_job(conn: sqlite3.Connection, money_db) -> dict:
    tax = hubdb.load_taxonomy(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        counts = verified_pass(conn, money_db, tax)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return counts
