from __future__ import annotations

import re
import statistics
import unicodedata
from collections import defaultdict
from datetime import date, timedelta

from . import engine, hubdb

KINDS = ("category", "merchant", "series", "bill", "rule", "txn")
RULE_KINDS = ("category", "merchant", "series", "bill", "rule")
MODES = ("in", "out")
VISIBILITIES = ("private", "household")
VIEWER = 1
NAME_MAX = 40
ACTIONS = ("create", "rename", "archive", "add", "remove", "reorder")
STARTERS = (("ai", "AI", ("subscriptions.tech.ai",)), ("house", "House", ("rent", "utilities", "household", "shopping.home")))
STARTERS_SETTING = "folders.starters_seeded"

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def fold(s: str | None) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    return _NON_ALNUM.sub(" ", s).strip()


def slugify(name: str) -> str:
    return fold(name).replace(" ", "-")[:32].strip("-") or "folder"


def unique_slug(conn, owner_id: int, name: str) -> str:
    base = slugify(name)
    have = {r[0] for r in conn.execute("SELECT slug FROM folders WHERE owner_id=?", (owner_id,))}
    slug, n = base, 2
    while slug in have:
        slug = f"{base[:29]}-{n}"
        n += 1
    return slug


def visible(folder: dict, viewer: int) -> bool:
    return folder.get("owner_id") == viewer or folder.get("visibility") == "household"


def resolve_category(tax, ref: str | None) -> str | None:
    seen = set()
    cur = ref
    while cur in tax.nodes and cur not in seen:
        seen.add(cur)
        n = tax.nodes[cur]
        if not n.get("archived"):
            return cur
        cur = n.get("merged_into")
    return None


def category_nodes(tax, node: str) -> set[str]:
    return set(tax.descendants(node))


def seed_starters(conn, tax) -> int:
    if hubdb.get_setting(conn, STARTERS_SETTING):
        return 0
    made = 0
    stamp = hubdb.now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        sort = (conn.execute("SELECT max(sort) FROM folders WHERE owner_id=?", (VIEWER,)).fetchone()[0] or 0)
        for slug, name, cats in STARTERS:
            if conn.execute("SELECT 1 FROM folders WHERE owner_id=? AND slug=?", (VIEWER, slug)).fetchone():
                continue
            sort += 1
            fid = conn.execute("INSERT INTO folders(owner_id, visibility, slug, name, sort, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                               (VIEWER, "private", slug, name, sort, stamp, stamp)).lastrowid
            refs = list(dict.fromkeys(r for r in (resolve_category(tax, c) for c in cats) if r))
            for ref in refs:
                conn.execute("INSERT INTO folder_members(folder_id, kind, ref, mode, created_at, created_by) VALUES(?,?,?,?,?,?)",
                             (fid, "category", ref, "in", stamp, "starter"))
            made += 1
        hubdb.set_setting(conn, STARTERS_SETTING, stamp)
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return made


def whole_cents(t: dict) -> int:
    return t.get("split_total_cents", t["amount_cents"])


def bank_id(t: dict) -> str:
    return t.get("split_of") or t["transaction_id"]


def series_spec(key: str, series: dict | None) -> tuple[str, bool, int | None]:
    mk, _, rest = key.rpartition("|")
    direction, _, band = rest.partition("@")
    typ = None
    if band:
        typ = series["typical_cents"] if series and series.get("band") else int(band) * 100 if band.isdigit() else None
    return mk, direction == "in", typ


def in_band(t: dict, typ: int | None) -> bool:
    return typ is None or abs(abs(whole_cents(t)) - typ) <= 0.12 * typ + 100


def context(recurring: list[dict], bills: list[dict], rules: list[dict]) -> dict:
    return {"series": {s["series_key"]: s for s in recurring},
            "bills": {str(b["id"]): (b.get("series_key") if b.get("matched") else None) for b in bills},
            "rules": {str(r["id"]): r for r in rules}}


def _series_for(m: dict, ctx: dict) -> str | None:
    if m["kind"] == "series":
        return m["ref"]
    return ctx["bills"].get(str(m["ref"]))


def build_index(folders: list[dict], members: dict[int, list[dict]], txns: list[dict], tax, ctx: dict) -> tuple[dict, dict]:
    by_cat: dict[str, list] = defaultdict(list)
    by_merchant: dict[str, list] = defaultdict(list)
    by_series: dict[str, list] = defaultdict(list)
    by_rule: list = []
    txn_in: dict[str, list] = defaultdict(list)
    txn_out: dict[str, list] = defaultdict(list)
    for f in folders:
        fid = f["id"]
        for i, m in enumerate(members.get(fid, ())):
            k = m["kind"]
            if k == "category":
                node = resolve_category(tax, m["ref"])
                for n in category_nodes(tax, node) if node else ():
                    by_cat[n].append((fid, i))
            elif k == "merchant":
                by_merchant[m["ref"]].append((fid, i))
            elif k in ("series", "bill"):
                key = _series_for(m, ctx)
                if key:
                    mk, inflow, typ = series_spec(key, ctx["series"].get(key))
                    by_series[mk].append((fid, i, inflow, typ))
            elif k == "rule":
                r = ctx["rules"].get(str(m["ref"]))
                if r:
                    by_rule.append((fid, i, r))
            elif k == "txn":
                (txn_out if m.get("mode") == "out" else txn_in)[m["ref"]].append((fid, i))
    membership: dict[int, list[str]] = {f["id"]: [] for f in folders}
    counts: dict[int, dict[int, int]] = {f["id"]: defaultdict(int) for f in folders}
    for t in txns:
        tid, bid = t["transaction_id"], bank_id(t)
        hits: dict[int, list[int]] = defaultdict(list)
        for fid, i in by_cat.get(t["category"], ()):
            hits[fid].append(i)
        for fid, i in by_merchant.get(t["merchant_key"], ()):
            hits[fid].append(i)
        for fid, i, inflow, typ in by_series.get(t["merchant_key"], ()):
            if (whole_cents(t) > 0) == inflow and in_band(t, typ):
                hits[fid].append(i)
        for fid, i, r in by_rule:
            if engine.rule_matches(r, t):
                hits[fid].append(i)
        for ref in {tid, bid}:
            for fid, i in txn_in.get(ref, ()):
                hits[fid].append(i)
        outs: dict[int, list[int]] = defaultdict(list)
        for ref in {tid, bid}:
            for fid, i in txn_out.get(ref, ()):
                outs[fid].append(i)
        for fid, idx in outs.items():
            for i in idx:
                counts[fid][i] += 1
        for fid, idx in hits.items():
            for i in idx:
                counts[fid][i] += 1
            if fid not in outs:
                membership[fid].append(tid)
    return membership, {fid: dict(c) for fid, c in counts.items()}


def figures(membership: dict[int, list[str]], rows: dict[str, dict]) -> dict[int, dict]:
    out = {}
    for fid, ids in membership.items():
        by_month: dict[str, int] = defaultdict(int)
        n: dict[str, int] = defaultdict(int)
        for tid in dict.fromkeys(ids):
            t = rows[tid]
            if engine.is_spend(t):
                m = t["date"][:7]
                by_month[m] += -t["amount_cents"]
                n[m] += 1
        out[fid] = {"by_month": dict(by_month), "count_by_month": dict(n)}
    return out


def evaluate(folder_rows: list[dict], member_rows: list[dict], txns: list[dict], tax, recurring: list[dict],
             bills: list[dict], rules: list[dict]) -> dict:
    members: dict[int, list[dict]] = defaultdict(list)
    # A charge put in a folder while it was pending stays there once it posts, unless the posted one has its own place.
    holds = engine.posted_holds(txns)
    own = {(m["folder_id"], m["ref"]) for m in member_rows if m["kind"] == "txn"}
    for m in sorted(member_rows, key=lambda m: (KINDS.index(m["kind"]) if m["kind"] in KINDS else 99, m["created_at"], m["ref"])):
        hold, tilde, part = m["ref"].partition("~")
        if m["kind"] == "txn" and hold in holds:
            m = {**m, "ref": holds[hold] + tilde + part}
            if (m["folder_id"], m["ref"]) in own:
                continue
        members[m["folder_id"]].append(dict(m))
    folders = sorted((dict(f) for f in folder_rows), key=lambda f: (f["sort"], f["id"]))
    ctx = context(recurring, bills, rules)
    rows = {t["transaction_id"]: t for t in txns}
    membership, counts = build_index(folders, members, txns, tax, ctx)
    return {"folders": folders, "members": dict(members), "membership": membership, "member_counts": counts,
            "figures": figures(membership, rows), "rows": rows, "ctx": ctx}


def live_category_refs(fdata: dict) -> list[str]:
    return [m["ref"] for f in fdata["folders"] if not f.get("archived_at") for m in fdata["members"].get(f["id"], ()) if m["kind"] == "category"]


def _member_matches(m: dict, t: dict, tax, ctx: dict, nodes: dict) -> bool:
    k = m["kind"]
    if k == "category":
        if m["ref"] not in nodes:
            node = resolve_category(tax, m["ref"])
            nodes[m["ref"]] = category_nodes(tax, node) if node else set()
        return t["category"] in nodes[m["ref"]]
    if k == "merchant":
        return t["merchant_key"] == m["ref"]
    if k in ("series", "bill"):
        key = _series_for(m, ctx)
        if not key:
            return False
        mk, inflow, typ = series_spec(key, ctx["series"].get(key))
        return t["merchant_key"] == mk and (whole_cents(t) > 0) == inflow and in_band(t, typ)
    if k == "rule":
        r = ctx["rules"].get(str(m["ref"]))
        return bool(r) and engine.rule_matches(r, t)
    if k == "txn":
        return m["ref"] in (t["transaction_id"], bank_id(t))
    return False


def _second_way(members: list[dict], txns: list[dict], tax, ctx: dict) -> dict[str, int]:
    ins = [m for m in members if m.get("mode") != "out"]
    outs = [m for m in members if m.get("mode") == "out"]
    picked = {}
    nodes: dict[str, set] = {}
    for t in txns:
        if any(_member_matches(m, t, tax, ctx, nodes) for m in ins) and not any(_member_matches(m, t, tax, ctx, nodes) for m in outs):
            picked[t["transaction_id"]] = t
    by_month: dict[str, int] = defaultdict(int)
    for t in picked.values():
        if engine.role_of(t) in engine.OUTFLOW_ROLES:
            by_month[t["date"][:7]] += -t["amount_cents"]
    return dict(by_month)


def checks(fdata: dict, txns: list[dict], tax, ts: dict) -> list[dict]:
    live = [f for f in fdata["folders"] if not f.get("archived_at")]
    ctx = fdata["ctx"]
    cats = [m for f in live for m in fdata["members"].get(f["id"], ()) if m["kind"] == "category"]
    bad_refs = sum(1 for m in cats if resolve_category(tax, m["ref"]) is None)
    out = [{"id": "folder_categories", "label": "Folder categories resolve", "ok": bad_refs == 0,
            "detail": f"{len(cats)} category members in {len(live)} folders, {bad_refs} on a missing or retired category",
            "basis": "every category a folder holds is a live node (a merged one follows its target; an archived one is an error, "
                     "never a silent switch to its parent)"}]
    off = 0
    for f in live:
        fig = {m: v for m, v in fdata["figures"][f["id"]]["by_month"].items() if v}
        again = {m: v for m, v in _second_way(fdata["members"].get(f["id"], []), txns, tax, ctx).items() if v}
        off += sum(1 for m in fig.keys() | again.keys() if fig.get(m, 0) != again.get(m, 0))
    out.append({"id": "folder_totals", "label": "Folder totals add up", "ok": off == 0,
                "detail": f"{len(live)} folders, {off} folder-months not equal to their member rows' spend",
                "basis": "a folder's figure equals the spend of its distinct member rows, found again row by row without the index"})
    single = 0
    bad_months = 0
    for f in live:
        ms = fdata["members"].get(f["id"], [])
        if len(ms) != 1 or ms[0]["kind"] != "category" or ms[0].get("mode") == "out":
            continue
        node = resolve_category(tax, ms[0]["ref"])
        if not node:
            continue
        single += 1
        fig = fdata["figures"][f["id"]]["by_month"]
        bad_months += sum(1 for m in ts["months"] if fig.get(m, 0) != ts["by_month"][m].get(node, 0))
    out.append({"id": "folder_category_match", "label": "One-category folders equal their category", "ok": bad_months == 0,
                "detail": f"{single} one-category folders, {bad_months} months not equal to the category's roll-up",
                "basis": "a folder made of one category is that category's spend, every month, to the cent"})
    twice = sum(len(ids) - len(set(ids)) for ids in fdata["membership"].values())
    out.append({"id": "folder_once", "label": "Each charge once per folder", "ok": twice == 0,
                "detail": f"{len(fdata['membership'])} folders, {twice} rows listed twice",
                "basis": "a folder's rows are a set: a charge several members match is still one row"})
    return out


def members_summary(members: list[dict]) -> dict:
    s = {"categories": 0, "merchants": 0, "series": 0, "bills": 0, "rules": 0, "added": 0, "left_out": 0}
    for m in members:
        if m["kind"] == "txn":
            s["left_out" if m.get("mode") == "out" else "added"] += 1
        else:
            s[{"category": "categories", "merchant": "merchants", "series": "series", "bill": "bills", "rule": "rules"}[m["kind"]]] += 1
    return s


def typical(by_month: dict[str, int], months: list[str]) -> int | None:
    vals = [by_month.get(m, 0) for m in months]
    return int(statistics.median(vals)) if len(vals) >= 2 else None


PERIOD_GRAMMAR = ("this-month | last-month | this-quarter | last-quarter | ytd | last-year | last-Nd (e.g. last-90d) | "
                  "YYYY-MM | YYYY-Qn | YYYY-MM-DD:YYYY-MM-DD")


def _month_end(y: int, m: int) -> date:
    return (date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)) - timedelta(days=1)


def parse_period(p: str, today: date) -> tuple[date, date]:
    p = (p or "").strip().lower()
    q0 = 3 * ((today.month - 1) // 3) + 1
    if p == "this-month":
        return today.replace(day=1), today
    if p == "last-month":
        last = today.replace(day=1) - timedelta(days=1)
        return last.replace(day=1), last
    if p == "this-quarter":
        return date(today.year, q0, 1), today
    if p == "last-quarter":
        end = date(today.year, q0, 1) - timedelta(days=1)
        return date(end.year, end.month - 2, 1), end
    if p == "ytd":
        return date(today.year, 1, 1), today
    if p == "last-year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    m = re.fullmatch(r"last-(\d{1,4})d", p)
    if m and 1 <= int(m.group(1)) <= 3660:
        return today - timedelta(days=int(m.group(1)) - 1), today
    m = re.fullmatch(r"(\d{4})-(\d{2})", p)
    if m and 1 <= int(m.group(2)) <= 12:
        y, mo = int(m.group(1)), int(m.group(2))
        return date(y, mo, 1), _month_end(y, mo)
    m = re.fullmatch(r"(\d{4})-q([1-4])", p)
    if m:
        y, q = int(m.group(1)), int(m.group(2))
        return date(y, 3 * q - 2, 1), _month_end(y, 3 * q)
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}):(\d{4}-\d{2}-\d{2})", p)
    if m:
        try:
            a, b = date.fromisoformat(m.group(1)), date.fromisoformat(m.group(2))
        except ValueError:
            raise ValueError(f"bad period {p!r}; use {PERIOD_GRAMMAR}")
        if a <= b:
            return a, b
    raise ValueError(f"bad period {p!r}; use {PERIOD_GRAMMAR}")


def resolve(name: str, entries: list[tuple[str, str]]) -> tuple[str | None, list[str]]:
    for tier in (lambda i, l: i == name, lambda i, l: l == name, lambda i, l: fold(l) == fold(name) or fold(i) == fold(name)):
        hits = list(dict.fromkeys(i for i, l in entries if tier(i, l)))
        if len(hits) == 1:
            return hits[0], []
        if hits:
            return None, hits
    q = fold(name)
    loose = [i for i, l in entries if q and (q in fold(l) or fold(l) in q or q in fold(i))] if q else []
    return None, list(dict.fromkeys(loose))
