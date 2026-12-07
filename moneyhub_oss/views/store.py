from __future__ import annotations

import json
import sqlite3

from .. import hubdb
from . import schema

DEFAULT_HOME = {
    "version": 1,
    "pages": [
        {
            "id": "home",
            "title": "Home",
            "cards": [
                {"id": "this-month", "title": "This month", "widget": "stat",
                 "query": {"source": "spending", "metric": "sum"}},
                {"id": "net-worth", "title": "Net worth", "widget": "stat",
                 "query": {"source": "balances", "metric": "sum"}},
                {"id": "coming-up", "title": "Coming up", "widget": "list",
                 "query": {"source": "bills", "metric": "sum", "limit": 6}},
                {"id": "by-category", "title": "Spending by category", "widget": "bar",
                 "query": {"source": "spending", "group": "category", "metric": "sum"}},
                {"id": "recent", "title": "Recent transactions", "widget": "table",
                 "query": {"source": "transactions", "metric": "sum", "limit": 10}},
            ],
        }
    ],
}
DEFAULT_TEXT = json.dumps(schema.normalise(DEFAULT_HOME), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


class StoreError(ValueError):
    pass


class StoreLimit(StoreError):
    status = 409


MAX_VIEWS = 20
MAX_REVISIONS = 50


def _dump(layout: dict) -> str:
    return json.dumps(layout, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _load(text) -> dict:
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        raise StoreError("the stored view is not valid JSON") from None
    try:
        return schema.normalise(value)
    except schema.SchemaError as exc:
        raise StoreError(f"the stored view is invalid: {exc}") from None


def _begin(conn) -> bool:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "within a transaction" in str(exc):
            return False
        raise
    return True


def _parents_key(view_id: str) -> str:
    return f"views.parents.{view_id}"


def _parents(conn, view_id: str) -> dict[int, int]:
    text = hubdb.get_setting(conn, _parents_key(view_id))
    try:
        data = json.loads(text) if text else {}
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    found = {}
    for key, value in data.items():
        try:
            revision = int(key)
        except (TypeError, ValueError):
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            found[revision] = value
    return found


def _remember(conn, view_id: str, revision: int, parent: int) -> None:
    parents = _parents(conn, view_id)
    parents[revision] = parent
    hubdb.set_setting(conn, _parents_key(view_id),
                      json.dumps(parents, sort_keys=True, separators=(",", ":"), ensure_ascii=True))


def ensure_default(conn) -> None:
    if conn.execute("SELECT 1 FROM views WHERE id='home'").fetchone() is None:
        stamp = hubdb.now()
        conn.execute("INSERT OR IGNORE INTO views(id, name, layout_json, revision, updated_at, updated_by) "
                     "VALUES(?,?,?,?,?,?)", ("home", "Home", DEFAULT_TEXT, 1, stamp, "system"))
        conn.execute('INSERT OR IGNORE INTO view_revisions(view_id, revision, layout_json, at, "by", token_id) '
                     "VALUES(?,?,?,?,?,?)", ("home", 1, DEFAULT_TEXT, stamp, "system", None))


def get(conn, view_id: str = "home") -> dict:
    ensure_default(conn)
    row = conn.execute("SELECT name, layout_json, revision, updated_at, updated_by FROM views WHERE id=?",
                       (view_id,)).fetchone()
    if row is None:
        raise KeyError(f"no view {view_id}")
    name, text, revision, updated_at, updated_by = row
    return {"id": view_id, "name": name, "layout": _load(text), "revision": revision,
            "updated_at": updated_at, "updated_by": updated_by}


def list(conn) -> list[dict]:
    ensure_default(conn)
    return [{"id": row[0], "name": row[1], "revision": row[2], "updated_at": row[3], "updated_by": row[4]}
            for row in conn.execute("SELECT id, name, revision, updated_at, updated_by FROM views ORDER BY id")]


def revisions(conn, view_id: str = "home") -> list[dict]:
    ensure_default(conn)
    return [{"revision": row[0], "layout": _load(row[1]), "at": row[2], "by": row[3], "token_id": row[4]}
            for row in conn.execute('SELECT revision, layout_json, at, "by", token_id FROM view_revisions '
                                    "WHERE view_id=? ORDER BY revision", (view_id,))]


def _prune(conn, view_id: str, current: int) -> None:
    protected = {current}
    if view_id == "home":
        protected.add(1)
    total = conn.execute("SELECT count(*) FROM view_revisions WHERE view_id=?", (view_id,)).fetchone()[0]
    excess = total - MAX_REVISIONS
    if excess <= 0:
        return
    marks = ",".join("?" for _ in protected)
    rows = conn.execute(f"SELECT revision FROM view_revisions WHERE view_id=? AND revision NOT IN ({marks}) "
                        "ORDER BY revision LIMIT ?", (view_id, *sorted(protected), excess)).fetchall()
    gone = [row[0] for row in rows]
    if gone:
        conn.execute(f"DELETE FROM view_revisions WHERE view_id=? AND revision IN ({','.join('?' for _ in gone)})",
                     (view_id, *gone))


def save(conn, view_id: str, layout, name: str | None = None, by: str = "agent",
         token_id: int | None = None, audit=None) -> dict:
    ident = schema.view_id(view_id)
    clean = schema.normalise(layout)
    text = _dump(clean)
    if name is not None:
        name = schema.title(name, "view name")
    if token_id is not None and (not isinstance(token_id, int) or isinstance(token_id, bool)):
        raise StoreError("token_id must be a whole number or null")
    if not isinstance(by, str) or not by.strip() or len(by) > 40:
        raise StoreError("by must be a short label")
    ensure_default(conn)
    began = _begin(conn)
    try:
        row = conn.execute("SELECT name, revision FROM views WHERE id=?", (ident,)).fetchone()
        if row is None:
            held = conn.execute("SELECT count(*) FROM views").fetchone()[0]
            if held >= MAX_VIEWS:
                raise StoreLimit(f"a store holds at most {MAX_VIEWS} views")
        newest = conn.execute("SELECT max(revision) FROM view_revisions WHERE view_id=?", (ident,)).fetchone()[0] or 0
        revision = max(row[1] if row else 0, newest) + 1
        parent = row[1] if row else 0
        if name is None:
            name = row[0] if row else clean["pages"][0]["title"]
        stamp = hubdb.now()
        conn.execute("INSERT INTO views(id, name, layout_json, revision, updated_at, updated_by) VALUES(?,?,?,?,?,?) "
                     "ON CONFLICT(id) DO UPDATE SET name=excluded.name, layout_json=excluded.layout_json, "
                     "revision=excluded.revision, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                     (ident, name, text, revision, stamp, by))
        conn.execute('INSERT INTO view_revisions(view_id, revision, layout_json, at, "by", token_id) '
                     "VALUES(?,?,?,?,?,?)", (ident, revision, text, stamp, by, token_id))
        _remember(conn, ident, revision, parent)
        _prune(conn, ident, revision)
        if audit is not None:
            audit(revision)
        if began:
            conn.execute("COMMIT")
    except BaseException:
        if began:
            conn.execute("ROLLBACK")
        raise
    return {"id": ident, "name": name, "layout": clean, "revision": revision, "updated_at": stamp, "updated_by": by}


def undo(conn, view_id: str = "home", by: str = "agent") -> dict:
    ensure_default(conn)
    row = conn.execute("SELECT name, revision FROM views WHERE id=?", (view_id,)).fetchone()
    if row is None:
        raise KeyError(f"no view {view_id}")
    parent = _parents(conn, view_id).get(row[1])
    if parent is None:
        parent = row[1] - 1 if row[1] > 1 else 0
    previous = conn.execute('SELECT revision, layout_json FROM view_revisions '
                            "WHERE view_id=? AND revision=?", (view_id, parent)).fetchone()
    if previous is None:
        raise StoreError("this view has no earlier revision")
    clean = _load(previous[1])
    stamp = hubdb.now()
    began = _begin(conn)
    try:
        conn.execute("UPDATE views SET layout_json=?, revision=?, updated_at=?, updated_by=? WHERE id=?",
                     (_dump(clean), previous[0], stamp, by, view_id))
        if began:
            conn.execute("COMMIT")
    except BaseException:
        if began:
            conn.execute("ROLLBACK")
        raise
    return {"id": view_id, "name": row[0], "layout": clean, "revision": previous[0],
            "updated_at": stamp, "updated_by": by, "undone_from": row[1]}


def reset(conn, view_id: str = "home", by: str = "agent", token_id: int | None = None) -> dict:
    if view_id != "home":
        raise StoreError("only the home view has a built-in default")
    ensure_default(conn)
    return save(conn, "home", DEFAULT_HOME, "Home", by, token_id)
