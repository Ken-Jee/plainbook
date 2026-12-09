from __future__ import annotations

import json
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
        st["cooldown"] = _now() < until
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
        if started and (_now() - datetime.fromisoformat(started)).total_seconds() > STALE_S:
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
            ok = True
        except Exception as e:
            from .sources import SourcesFailed
            if isinstance(e, SourcesFailed):
                error, counts = str(e), e.counts
            else:
                error = f"{source.name} sync failed: {str(e)[:140] or type(e).__name__}"
        if ok and receipts:
            try:
                matched = receipts()
            except Exception as e:
                matched = None
                error = f"sync ok; matching receipts failed ({type(e).__name__})"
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
