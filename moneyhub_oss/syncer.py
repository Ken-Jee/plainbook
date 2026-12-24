from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import hubdb

COOLDOWN_MIN = 10
MARKER = "sync-request"
STALE_S = 1800
NO_SOURCE = "no bank source configured (set MONEYHUB_BANK_SOURCE)"
SOURCE_KEY = "sync.source"


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def state(conn) -> dict:
    raw = hubdb.get_setting(conn, "sync.state")
    st = json.loads(raw) if raw else {"state": "idle"}
    fin = st.get("finished_at")
    if fin:
        until = datetime.fromisoformat(fin) + timedelta(minutes=COOLDOWN_MIN)
        st["cooldown_until"] = until.isoformat()
        # A finish in the future comes from a clock that was wrong.
        st["cooldown"] = until - timedelta(minutes=COOLDOWN_MIN) <= _now() < until
    else:
        st["cooldown"] = False
    return st


def _save(conn, st: dict) -> None:
    hubdb.set_setting(conn, "sync.state", json.dumps(st))


def _remove_marker(data_dir: Path) -> None:
    try:
        (data_dir / MARKER).unlink()
    except FileNotFoundError:
        pass


def source_name(conn) -> str | None:
    return hubdb.get_setting(conn, SOURCE_KEY) or None


def publish_source(conn, name: str | None) -> None:
    hubdb.set_setting(conn, SOURCE_KEY, name or "")


def request(conn, data_dir: Path, source_name: str | None = None) -> dict:
    st = state(conn)
    if not source_name:
        return {**st, "accepted": False, "reason": NO_SOURCE}
    if st.get("state") in ("requested", "syncing"):
        started = st.get("requested_at") or st.get("started_at")
        if started and abs((_now() - datetime.fromisoformat(started)).total_seconds()) > STALE_S:
            st = {"state": "failed", "error": "the previous request never finished", "finished_at": _now().isoformat()}
        else:
            return {**st, "accepted": False, "reason": "already running"}
    if st.get("cooldown"):
        return {**st, "accepted": False, "reason": "cooldown"}
    ts = _now().isoformat()
    conn.execute("INSERT INTO sync_requests(requested_at, state) VALUES(?,?)", (ts, "requested"))
    new = {"state": "requested", "requested_at": ts}
    _save(conn, new)
    (data_dir / MARKER).write_text(ts + "\n")
    return {**new, "accepted": True, "cooldown": False}


def carry_edits(conn, bank_db) -> None:
    """Moves what a person wrote on a hold to the charge the bank posted for it. Safe to run again: a sync that
    stopped between the two databases is finished by the next one. Receipts follow in receipts/match.py."""
    if not Path(bank_db).is_file():
        return
    with closing(sqlite3.connect(f"{Path(bank_db).absolute().as_uri()}?mode=ro", uri=True)) as bank:
        posted = bank.execute("SELECT pending_transaction_id, transaction_id, abs(amount_cents) FROM transactions "
                              "WHERE pending=0 AND pending_transaction_id IS NOT NULL GROUP BY 1 HAVING count(*)=1").fetchall()
    edited = {r[0].split("~")[0] for r in conn.execute(
        "SELECT transaction_id FROM txn_overrides UNION SELECT transaction_id FROM txn_splits "
        "UNION SELECT ref FROM folder_members WHERE kind='txn'")}
    moves = [row for row in posted if row[0] in edited]
    if not moves:
        return
    fields = [r[1] for r in conn.execute("PRAGMA table_info(txn_overrides)") if r[1] not in ("transaction_id", "updated_at")]
    conn.execute("BEGIN IMMEDIATE")
    try:
        for old, new, cents in moves:
            own = {table: conn.execute(f"SELECT 1 FROM {table} WHERE transaction_id=? LIMIT 1", (new,)).fetchone()
                   for table in ("txn_overrides", "txn_splits")}
            # What was already written on the posted charge stays; the hold only fills what is blank.
            for field in fields:
                conn.execute(f"""UPDATE txn_overrides SET {field}=(SELECT {field} FROM txn_overrides WHERE transaction_id=?1)
                                 WHERE transaction_id=?2 AND coalesce({field}, '') IN ('', '[]')
                                   AND EXISTS(SELECT 1 FROM txn_overrides WHERE transaction_id=?1)""", (old, new))
            conn.execute("UPDATE OR IGNORE txn_overrides SET transaction_id=?2 WHERE transaction_id=?1", (old, new))
            conn.execute("DELETE FROM txn_overrides WHERE transaction_id=?", (old,))
            if not own["txn_splits"]:
                conn.execute("""UPDATE txn_splits SET transaction_id=?2 WHERE transaction_id=?1 AND source<>'receipt'
                                AND (SELECT abs(sum(amount_cents)) FROM txn_splits WHERE transaction_id=?1 AND source<>'receipt')=?3""",
                             (old, new, cents))
            conn.execute("""UPDATE OR IGNORE folder_members SET ref=?2||substr(ref, length(?1)+1)
                            WHERE kind='txn' AND (ref=?1 OR substr(ref, 1, length(?1)+1)=?1||'~')""", (old, new))
            if not any(own.values()):
                # Undo finds the edit under its new place.
                conn.execute("""UPDATE feedback SET target_id=replace(target_id, ?1, ?2), payload=replace(payload, json_quote(?1), json_quote(?2)),
                                  before=replace(before, json_quote(?1), json_quote(?2))
                                WHERE target='txn' AND (target_id=?1 OR substr(target_id, 1, length(?1)+1)=?1||'~')""", (old, new))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def run(conn, data_dir: Path, source=None, cfg=None, receipts=None, statements=None, forced=False) -> dict:
    if not forced:
        _remove_marker(data_dir)
    if source is None:
        return {"state": "skipped", "reason": NO_SOURCE}
    st = state(conn)
    started = _now().isoformat()
    if not forced and st.get("cooldown") and st.get("state") not in ("requested",):
        skipped = {**st, "state": st.get("state", "idle"), "skipped_at": started, "skipped": "cooldown"}
        _save(conn, skipped)
        return {"state": "skipped", "reason": "cooldown", "cooldown_until": st.get("cooldown_until")}
    rid = conn.execute("SELECT id FROM sync_requests WHERE state='requested' ORDER BY id DESC LIMIT 1").fetchone()
    rid = rid[0] if rid else conn.execute("INSERT INTO sync_requests(requested_at, state) VALUES(?,?)", (started, "requested")).lastrowid
    _save(conn, {"state": "syncing", "requested_at": st.get("requested_at", started), "started_at": started})
    conn.execute("UPDATE sync_requests SET state='syncing', started_at=? WHERE id=?", (started, rid))
    final: dict | None = None
    error = None
    counts: dict = {}
    matched = None
    imported = None
    ok = False
    try:
        try:
            got = source.sync(cfg) or {}
            counts = {k: int(got[k]) for k in ("added", "modified", "removed") if isinstance(got.get(k), int)}
            error = got.get("note")
            ok = True
        except Exception as e:
            from .sources import SourcesFailed, failure
            if isinstance(e, SourcesFailed):
                error, counts = str(e), e.counts
            else:
                error = failure(source.name, e)
        if cfg:
            try:
                carry_edits(conn, cfg.bank_db)
            except sqlite3.Error as e:
                error = "; ".join(filter(None, (error, f"your notes on posted holds wait for the next sync ({type(e).__name__})")))
        if ok and receipts:
            try:
                matched = receipts()
            except Exception as e:
                matched = None
                error = "; ".join(filter(None, (error, f"sync ok; matching receipts failed ({type(e).__name__})")))
        if statements:
            try:
                imported = statements()
            except Exception as e:
                imported = {"file": "failed", "reason": type(e).__name__}
    except BaseException as e:
        ok = False
        error = f"sync job died: {type(e).__name__}"
        raise
    finally:
        finished = _now().isoformat()
        final = {"state": "done" if ok else "failed", "requested_at": st.get("requested_at", started), "started_at": started,
                 "finished_at": finished, "error": error, **counts, "receipts": matched, "statements": imported}
        _save(conn, final)
        conn.execute("UPDATE sync_requests SET state=?, finished_at=?, error=?, added=?, modified=?, removed=? WHERE id=?",
                     (final["state"], finished, error, counts.get("added"), counts.get("modified"), counts.get("removed"), rid))
        if not forced:
            _remove_marker(data_dir)
    return final
