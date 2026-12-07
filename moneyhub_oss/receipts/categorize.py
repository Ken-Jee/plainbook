from __future__ import annotations

import json
import re
import sqlite3

from .. import engine, hubdb
from . import parse

CAT_SOURCES = ("line", "upc", "store_name", "name", "seed", "flag", "store_default")
USER_SOURCES = ("line", "upc", "store_name", "name")
CONFIDENCE = ("rule", "plain", "unconfirmed")
STATUSES = ("decoded", "linked", "pending_hint", "asked", "unmatched")
PROVEN = STATUSES + ("duplicate",)
FS_CONFIRM = 2

SEEDS = (
    ("groceries", "essential", ("MILK", "EGGS", "EGG", "BANANAS", "BANANA", "BREAD", "CHEESE", "YOGURT", "BUTTER", "APPLES",
                                "AVOCADOS", "SPINACH", "RICE", "PASTA", "TORTILLA", "STRAWBERRIES", "ONIONS", "TOMATO",
                                "GRAPES", "LIMES", "BEEF", "CHKN", "CHICKEN", "CEREAL")),
    ("household", "essential", ("TIDE", "BOUNTY", "TOWL", "TOWEL", "CHARMIN", "DAWN", "FEBREZE", "GLAD", "TRASH", "DETERGENT",
                                "BLEACH", "CLOROX", "LYSOL", "SPONGE")),
    ("shopping", "discretionary", ("HDMI", "CABLE", "CBL")),
)
FOOD = ("groceries", "essential")
NONFOOD = ("household", "essential")


def spread(amount: int, weights: list[int]) -> list[int]:
    n = len(weights)
    if not n or not amount:
        return [0] * n
    ws = [max(0, w) for w in weights]
    if not any(ws):
        ws = [1] * n
    total, sign, a = sum(ws), (1 if amount > 0 else -1), abs(amount)
    base = [a * w // total for w in ws]
    rem = [a * w % total for w in ws]
    for i in sorted(range(n), key=lambda i: (-rem[i], i))[:a - sum(base)]:
        base[i] += 1
    return [sign * b for b in base]


def allocate(lines: list[tuple[int, int]], coupon: int, taxes: list[tuple[int, list[int]]]) -> list[tuple[int, int]]:
    net = [c - d for c, d in lines]
    shares = spread(coupon, net)
    after = [n - s for n, s in zip(net, shares)]
    tax = [0] * len(lines)
    for amount, idx in taxes:
        idx = sorted(set(idx)) or list(range(len(lines)))
        for i, part in zip(idx, spread(amount, [after[i] for i in idx])):
            tax[i] += part
    return [(d + s, t) for (_, d), s, t in zip(lines, shares, tax)]


def agreeing_set(candidates: list[str], known: dict[str, int | None]) -> list[str] | None:
    agree = []
    for c in candidates:
        letters = [] if c == "(none)" else c.split("+")
        if letters and all(known.get(f) == 1 for f in letters):
            agree.append(letters)
    return agree[0] if len(agree) == 1 else None


def tax_groups(chk: dict, items: list[dict], tax_total: int, known: dict[str, int | None] | None = None) -> tuple[list[tuple[int, list[int]]], str]:
    flags = [it.get("flag") or "" for it in items]
    taxed = [i for i, it in enumerate(items) if it.get("taxed") == 1]
    groups, pool, by_store = [], 0, False
    rows = chk.get("taxes") if isinstance(chk.get("taxes"), list) else None
    learned = chk.get("learned") if isinstance(chk.get("learned"), dict) else {}
    fits = list(learned.values()) if rows is not None and len(learned) == len(rows) else [None] * len(rows or [])
    if rows is not None and sum(int(t[1] or 0) for t in rows) == tax_total:
        for (_rate, cents, fset), cands in zip(rows, fits):
            if not cents:
                continue
            if not (isinstance(fset, list) and fset) and isinstance(cands, list):
                fset = agreeing_set([c for c in cands if isinstance(c, str)], known or {})
                by_store = by_store or bool(fset)
            if isinstance(fset, list) and fset:
                idx = [i for i, f in enumerate(flags) if f in fset]
                if idx:
                    groups.append((int(cents), idx))
                    continue
            pool += int(cents)
    else:
        pool = tax_total
    basis = "each tax rate on the lines its checksum proved taxed" + (
        "; where several letter sets fit, the one this store's learned tax letters agree with" if by_store else "")
    if pool:
        if taxed:
            groups.append((pool, taxed))
            basis = "tax on the lines this receipt proved taxed"
        else:
            groups.append((pool, list(range(len(items)))))
            basis = "tax over every line (which lines are taxed is not known)"
    return groups, basis


def allocate_receipt(conn: sqlite3.Connection, rid: int) -> bool:
    r = conn.execute("SELECT status, store, store_number, subtotal_cents, tax_cents, total_cents, checks FROM receipts WHERE id=?", (rid,)).fetchone()
    if not r or r["status"] not in PROVEN or r["total_cents"] is None:
        return False
    chk = _loads(r["checks"])
    items = hubdb.rows(conn, "SELECT line, line_cents, discount_cents, flag, taxed FROM receipt_items WHERE receipt_id=? ORDER BY line", (rid,))
    if not items or any(it["line_cents"] is None for it in items):
        return False
    alloc = chk.get("alloc") if isinstance(chk.get("alloc"), dict) else {}
    own = alloc.get("item_disc")
    if not (isinstance(own, list) and len(own) == len(items)):
        own = [int(it["discount_cents"] or 0) for it in items]
    lines = [(int(it["line_cents"]), int(d)) for it, d in zip(items, own)]
    net = sum(c - d for c, d in lines)
    tax_total = int(r["tax_cents"] or 0)
    subtotal = r["subtotal_cents"] if r["subtotal_cents"] is not None else r["total_cents"] - tax_total
    coupon = net - subtotal
    if coupon < 0 or coupon > max(net, 0) or subtotal + tax_total != r["total_cents"]:
        return False
    known = {f["flag"]: f["taxed"] for f in hubdb.rows(conn, "SELECT flag, taxed FROM store_flags WHERE store_key=?",
                                                         (flags_key(r["store"], r["store_number"]),))}
    groups, basis = tax_groups(chk, items, tax_total, known)
    out = allocate(lines, coupon, groups)
    if sum(c - d + t for (c, _), (d, t) in zip(lines, out)) != r["total_cents"]:
        return False
    conn.executemany("UPDATE receipt_items SET discount_cents=?, tax_cents=? WHERE receipt_id=? AND line=?",
                     [(d, t, rid, it["line"]) for it, (d, t) in zip(items, out)])
    chk["alloc"] = {"item_disc": [d for _, d in lines], "coupon_cents": coupon, "basis": basis}
    conn.execute("UPDATE receipts SET checks=? WHERE id=?", (json.dumps(chk), rid))
    return True


def line_key(item: dict) -> str:
    return parse.normalize_desc(item.get("description") or item.get("raw_text") or "")


def single_engine(chk: dict) -> bool:
    return isinstance(chk, dict) and chk.get("single_engine") is True


def upc_confirmed(chk: dict, line: int) -> bool:
    once = chk.get("upc_read_once") if isinstance(chk, dict) else None
    return not single_engine(chk) and not (isinstance(once, list) and line in once)


def flags_key(store: str | None, number: str | None) -> str:
    store = store or "generic"
    return f"{store}:{number}" if number else store


def _compact(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def resolve(tax, node: str, role: str) -> str | None:
    if node in tax.nodes:
        return tax.normalise(node)
    return next((b for b in tax.buckets() if tax.role(b) == role), None)


def defaults_from_txns(txns: list[dict]) -> dict[str, tuple[str, int]]:
    out: dict[str, tuple[str, int, str]] = {}
    for t in txns:
        if t.get("amount_cents", 0) >= 0 or t.get("category_source") in ("edit", "split", "receipt") or t.get("split_of"):
            continue
        k = t["merchant_key"]
        cat, n, last = out.get(k, (None, 0, ""))
        if t["date"] >= last:
            cat, last = t["category"], t["date"]
        out[k] = (cat, n + 1, last)
    return {k: (c, n) for k, (c, n, _) in out.items()}


def bank_defaults(money_db, conn: sqlite3.Connection, tax) -> dict[str, tuple[str, int]]:
    from ..source import MoneySource
    merchants = {r["merchant_key"]: r for r in hubdb.rows(conn, "SELECT * FROM merchants")}
    try:
        if money_db is None:
            raise OSError("no bank store")
        src = MoneySource(money_db)
        try:
            raw = src.transactions()
        finally:
            src.close()
    except (sqlite3.Error, OSError):
        return {k: (tax.normalise(r["category"]), 0) for k, r in merchants.items() if r.get("category") and "|" not in k}
    overrides = {r["transaction_id"]: r for r in hubdb.rows(conn, "SELECT * FROM txn_overrides")}
    rules = hubdb.rows(conn, "SELECT * FROM rules ORDER BY id")
    return defaults_from_txns(engine.apply_overlays(raw, merchants, overrides, rules, tax))


def store_default(store: str | None, defaults: dict[str, tuple[str, int]]) -> str | None:
    s = _compact(store)
    if len(s) < 3 or s == "generic":
        return None
    exact = [k for k in defaults if _compact(k) == s]
    pick = exact or [k for k in defaults if _compact(k).startswith(s)]
    if not pick:
        return None
    k = min(pick, key=lambda k: (-defaults[k][1], k))
    return defaults[k][0]


class Context:

    def __init__(self, conn: sqlite3.Connection, tax, defaults: dict[str, tuple[str, int]]):
        self.tax = tax
        self.defaults = defaults
        self.rules = {(r["scope"], r["store"] or "", r["key"]): r["category"] for r in hubdb.rows(conn, "SELECT scope, store, key, category FROM item_rules")}
        self.taxed = {(r["store_key"], r["flag"]): r["taxed"] for r in hubdb.rows(conn, "SELECT store_key, flag, taxed FROM store_flags")}
        q = ",".join("?" * len(STATUSES))
        self.receipts = {r["id"]: dict(r, chk=_loads(r["checks"])) for r in hubdb.rows(
            conn, f"SELECT id, store, store_number, status, checks FROM receipts WHERE status IN ({q}) ORDER BY id", STATUSES)}
        self.items: dict[int, list[dict]] = {}
        for it in hubdb.rows(conn, f"SELECT r.id AS rid, i.* FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id "
                                   f"WHERE r.status IN ({q}) ORDER BY i.receipt_id, i.line", STATUSES):
            self.items.setdefault(it["rid"], []).append(it)
        food = resolve(tax, *FOOD)
        self.food = set(tax.descendants(food)) if food else set()
        self.food_target = food
        nonfood = resolve(tax, *NONFOOD)
        self.nonfood_target = nonfood
        self.seed_targets = [(resolve(tax, node, role), set(words)) for node, role, words in SEEDS]
        votes: dict[str, dict[str, set]] = {}
        for rid, its in self.items.items():
            r = self.receipts[rid]
            if single_engine(r["chk"]):
                continue
            fs = set(_fs_lines(r["chk"]))
            for it in its:
                if it["line"] not in fs:
                    continue
                got = self.user_rule(it, r)
                if got:
                    v = votes.setdefault(flags_key(r["store"], r["store_number"]), {"food": set(), "other": set()})
                    v["food" if got[0] in self.food else "other"].add(line_key(it) or f"{rid}:{it['line']}")
        self.fs_confirmed = {k for k, v in votes.items() if len(v["food"]) >= FS_CONFIRM and not v["other"]}

    def user_rule(self, it: dict, r: dict) -> tuple[str, str] | None:
        tax = self.tax
        if it.get("cat_source") == "line" and it.get("category"):
            return tax.normalise(it["category"]), "line"
        store = r["store"] or "generic"
        upc = it.get("upc") if parse.upc_ok(it.get("upc")) and upc_confirmed(r["chk"], it["line"]) else None
        if upc:
            cat = self.rules.get(("upc", store, upc)) or self.rules.get(("upc", "", upc))
            if cat:
                return tax.normalise(cat), "upc"
        key = line_key(it)
        if key:
            for scope, st in (("store_name", store), ("name", "")):
                cat = self.rules.get((scope, st, key))
                if cat:
                    return tax.normalise(cat), scope
        return None

    def seed(self, it: dict) -> str | None:
        words = set(line_key(it).split())
        hits = {t for t, seed_words in self.seed_targets if t and words & seed_words}
        return hits.pop() if len(hits) == 1 else None

    def line(self, it: dict, r: dict) -> tuple[str | None, str | None, str]:
        got = self.user_rule(it, r)
        if got:
            return got[0], got[1], "rule"
        cat = self.seed(it)
        if cat:
            return cat, "seed", "unconfirmed" if single_engine(r["chk"]) else "plain"
        default = store_default(r["store"], self.defaults)
        default = self.tax.normalise(default) if default else None
        fkey = flags_key(r["store"], r["store_number"])
        if it.get("flag") and self.taxed.get((fkey, it["flag"])) == 1:
            lean = default if default and default not in self.food else self.nonfood_target
            if lean:
                return lean, "flag", "unconfirmed"
        if fkey in self.fs_confirmed and it["line"] in _fs_lines(r["chk"]) and self.food_target:
            return self.food_target, "flag", "unconfirmed"
        if default:
            return default, "store_default", "unconfirmed"
        return None, None, "unconfirmed"


def _loads(raw) -> dict:
    try:
        v = json.loads(raw) if raw else {}
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def _fs_lines(chk: dict) -> list[int]:
    v = chk.get("fs_lines")
    return [x for x in v if isinstance(x, int)] if isinstance(v, list) else []


def plan(conn: sqlite3.Connection, tax, defaults: dict, receipt_ids=None, exclude=()) -> dict[int, list[tuple]]:
    ctx = Context(conn, tax, defaults)
    want = set(receipt_ids) if receipt_ids is not None else set(ctx.receipts)
    out: dict[int, list[tuple]] = {}
    for rid in sorted(want - set(exclude)):
        r = ctx.receipts.get(rid)
        if not r:
            continue
        for it in ctx.items.get(rid, []):
            new = ctx.line(it, r)
            if new != (it["category"], it["cat_source"], it["confidence"]):
                out.setdefault(rid, []).append((it["line"], *new))
    return out


def rule_matches(rule: dict, it: dict, store: str | None) -> bool:
    store = store or "generic"
    if rule["scope"] == "upc":
        return rule["key"] == it.get("upc") and (rule["store"] or "") in ("", store)
    if rule["scope"] == "store_name":
        return rule["store"] == store and rule["key"] == line_key(it)
    return rule["scope"] == "name" and rule["key"] == line_key(it)


def filed_by(conn: sqlite3.Connection, changes: dict[int, list[tuple]], rules: list[dict]) -> dict[int, list[tuple]]:
    out: dict[int, list[tuple]] = {}
    for rid, cs in changes.items():
        store = conn.execute("SELECT store FROM receipts WHERE id=?", (rid,)).fetchone()[0]
        cur = {it["line"]: it for it in hubdb.rows(conn, "SELECT * FROM receipt_items WHERE receipt_id=?", (rid,))}
        mine = [c for c in cs if c[0] in cur and any(cur[c[0]]["cat_source"] == r["scope"] and rule_matches(r, cur[c[0]], store) for r in rules)]
        if mine:
            out[rid] = mine
    return out


def write(conn: sqlite3.Connection, changes: dict[int, list[tuple]]) -> int:
    n = 0
    for rid, lines in changes.items():
        for line, cat, src, conf in lines:
            conn.execute("UPDATE receipt_items SET category=?, cat_source=?, confidence=? WHERE receipt_id=? AND line=?", (cat, src, conf, rid, line))
            n += 1
    return n


def recategorize(conn: sqlite3.Connection, tax, defaults: dict, receipt_ids=None, exclude=()) -> tuple[int, int]:
    changes = plan(conn, tax, defaults, receipt_ids, exclude)
    return write(conn, changes), len(changes)


def after_decode(conn: sqlite3.Connection, rid: int, money_db=None, defaults=None) -> None:
    allocate_receipt(conn, rid)
    status = conn.execute("SELECT status FROM receipts WHERE id=?", (rid,)).fetchone()[0]
    if status in STATUSES:
        tax = hubdb.load_taxonomy(conn)
        recategorize(conn, tax, defaults if defaults is not None else bank_defaults(money_db, conn, tax), [rid])


def run_all(conn: sqlite3.Connection, money_db) -> dict:
    conn.execute("BEGIN IMMEDIATE")
    try:
        ids = [r[0] for r in conn.execute(f"SELECT id FROM receipts WHERE status IN ({','.join('?' * len(PROVEN))}) ORDER BY id", PROVEN)]
        allocated = sum(1 for rid in ids if allocate_receipt(conn, rid))
        tax = hubdb.load_taxonomy(conn)
        lines, receipts = recategorize(conn, tax, bank_defaults(money_db, conn, tax))
        unconfirmed = conn.execute(f"SELECT count(DISTINCT i.receipt_id) FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id "
                                   f"WHERE r.status IN ({','.join('?' * len(STATUSES))}) AND i.confidence='unconfirmed'", STATUSES).fetchone()[0]
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return {"proven": len(ids), "allocated": allocated, "lines_changed": lines, "receipts_changed": receipts,
            "receipts_unconfirmed": unconfirmed}
