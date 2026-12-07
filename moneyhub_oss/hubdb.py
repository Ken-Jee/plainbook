from __future__ import annotations

import fcntl
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import migrations

MIGRATIONS = migrations.MIGRATIONS
HEAD = migrations.HEAD
open_store = migrations.open_store


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@contextmanager
def store_lock(path: Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path.with_name(path.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def open_hub(path: Path) -> sqlite3.Connection:
    with store_lock(path):
        conn = migrations.open_store(Path(path))
        if migrations.version(conn) > 0 and migrations.pending(conn, MIGRATIONS):
            from . import backup
            data_dir = Path(path).parent
            backup.create(data_dir, data_dir / "backups")
        migrations.apply(conn, migrations_list=MIGRATIONS)
    return conn


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO settings(key, value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


def rows(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def migrate_only(path: Path) -> list[int]:
    with store_lock(path):
        conn = migrations.open_store(Path(path))
        try:
            migrations.apply(conn, migrations_list=MIGRATIONS)
            return migrations.applied(conn)
        finally:
            conn.close()


def seed_taxonomy(conn: sqlite3.Connection) -> int:
    from .taxonomy import DEFAULT_NODES
    have = {r[0] for r in conn.execute("SELECT id FROM taxonomy")}
    n = 0
    stamp = now()
    for k, (nid, parent, label, role) in enumerate(DEFAULT_NODES):
        if nid in have:
            continue
        n += conn.execute("INSERT OR IGNORE INTO taxonomy(id, parent_id, label, role, sort, source, created_at, updated_at) "
                          "VALUES(?,?,?,?,?,?,?,?)", (nid, parent, label, role, k, "default", stamp, stamp)).rowcount
    return n


def load_taxonomy(conn: sqlite3.Connection):
    from .taxonomy import Taxonomy
    if not conn.execute("SELECT 1 FROM taxonomy LIMIT 1").fetchone():
        seed_taxonomy(conn)
    return Taxonomy(rows(conn, "SELECT * FROM taxonomy ORDER BY sort, label"))
