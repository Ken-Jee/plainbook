from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

from .. import hubdb

GENESIS = "0" * 64
CHECKPOINT_KEY = "agent_audit.checkpoint"
STATE_KEY = "agent_audit.state"
WRITE_REF_MAX = 120
COLUMNS = ("id", "at", "token_id", "tool", "data_type", "mode", "allowed", "rows", "write_ref", "prev_hash", "row_hash")
_FIELDS = ("id", "at", "token_id", "tool", "data_type", "mode", "allowed", "rows", "write_ref")
_LOCK = threading.Lock()


def _clock() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def _canonical(payload: dict) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def row_hash(prev_hash: str, payload: dict) -> str:
    return hashlib.sha256((prev_hash + _canonical(payload)).encode()).hexdigest()


def unknown_tool(name) -> str:
    raw = name if isinstance(name, str) else str(name)
    return "(unknown) " + hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _payload(row: dict) -> dict:
    payload = {key: row[key] for key in _FIELDS}
    names = ("actor_id", "household_id", "authority")
    context = tuple(row.get(key) for key in names)
    if all(value is None for value in context):
        return payload
    actor, household, authority = context
    if not all(isinstance(value, str) and len(value) == 32
               and all(char in "0123456789abcdef" for char in value) for value in (actor, household)):
        raise ValueError("invalid audit actor context")
    if authority not in ("agent", "browser", "receipt", "local-operator"):
        raise ValueError("invalid audit authority")
    payload.update(zip(names, context))
    return payload


def _checkpoint(hub) -> dict | None:
    text = hubdb.get_setting(hub, CHECKPOINT_KEY)
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("hash") else None


def _set_checkpoint(hub, record: dict) -> None:
    hubdb.set_setting(hub, CHECKPOINT_KEY, json.dumps(record, sort_keys=True, separators=(",", ":")))


def _state(hub) -> dict | None:
    text = hubdb.get_setting(hub, STATE_KEY)
    if not text:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    digest, count = data.get("hash"), data.get("count")
    if not isinstance(digest, str) or len(digest) != 64:
        return None
    if not isinstance(count, int) or isinstance(count, bool) or count < 0:
        return None
    return {"hash": digest, "count": count}


def _set_state(hub, digest: str, count: int) -> None:
    hubdb.set_setting(hub, STATE_KEY, json.dumps({"hash": digest, "count": count}, sort_keys=True, separators=(",", ":")))


def _count(hub) -> int:
    return int(hub.execute("SELECT count(*) FROM agent_audit").fetchone()[0])


def head(hub) -> str:
    state = _state(hub)
    if state:
        return state["hash"]
    row = hub.execute("SELECT row_hash FROM agent_audit ORDER BY id DESC LIMIT 1").fetchone()
    if row:
        return row["row_hash"]
    checkpoint = _checkpoint(hub)
    return checkpoint["hash"] if checkpoint else GENESIS


def _next_id(hub) -> int:
    newest = hub.execute("SELECT max(id) FROM agent_audit").fetchone()[0] or 0
    checkpoint = _checkpoint(hub)
    return max(newest, (checkpoint or {}).get("id") or 0) + 1


def _begin(hub) -> bool:
    try:
        hub.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "within a transaction" in str(exc):
            return False
        raise
    return True


def record(hub, token_id, tool: str, data_type: str, mode: str, allowed: bool, rows: int, write_ref: str | None = None) -> dict:
    if not isinstance(tool, str) or not tool:
        raise ValueError("tool required")
    if not isinstance(rows, int) or isinstance(rows, bool) or rows < 0:
        raise ValueError("rows must be a whole number of affected rows")
    if write_ref is not None and (not isinstance(write_ref, str) or len(write_ref) > WRITE_REF_MAX):
        raise ValueError(f"write_ref must be a short opaque string of at most {WRITE_REF_MAX} characters")
    for attempt in range(5):
        with _LOCK:
            began = False
            outer = False
            try:
                began = _begin(hub)
                outer = not began
                new_id = _next_id(hub)
                prev = head(hub)
                at = _stamp(_clock())
                payload = {"id": new_id, "at": at, "token_id": token_id, "tool": tool, "data_type": data_type, "mode": mode,
                           "allowed": 1 if allowed else 0, "rows": rows, "write_ref": write_ref}
                digest = row_hash(prev, payload)
                hub.execute("INSERT INTO agent_audit(id, at, token_id, tool, data_type, mode, allowed, rows, write_ref, prev_hash, row_hash) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (new_id, at, token_id, tool, data_type, mode, payload["allowed"], rows, write_ref, prev, digest))
                _set_state(hub, digest, _count(hub))
                if began:
                    hub.execute("COMMIT")
                return {"id": new_id, "at": at, "prev_hash": prev, "row_hash": digest}
            except sqlite3.OperationalError as exc:
                if began:
                    try:
                        hub.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                if "database is locked" not in str(exc).lower() or outer or attempt == 4:
                    raise
            except BaseException:
                if began:
                    hub.execute("ROLLBACK")
                raise
        time.sleep(0.02 * (2 ** (attempt + 1)))


def verify_chain(hub) -> bool:
    checkpoint = _checkpoint(hub)
    expected = checkpoint["hash"] if checkpoint else GENESIS
    seen = 0
    for row in hub.execute("SELECT * FROM agent_audit ORDER BY id"):
        data = dict(row)
        if data["prev_hash"] != expected:
            return False
        try:
            payload = _payload(data)
        except ValueError:
            return False
        if row_hash(data["prev_hash"], payload) != data["row_hash"]:
            return False
        expected = data["row_hash"]
        seen += 1
    state = _state(hub)
    if state:
        return state["hash"] == expected and state["count"] == seen
    return seen == 0


def entries(hub, limit: int = 50, before: int | None = None) -> dict:
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
        raise ValueError("limit must be a whole number from 1 to 200")
    if before is not None and (not isinstance(before, int) or isinstance(before, bool) or before < 1):
        raise ValueError("before must be a positive id")
    cols = ", ".join(COLUMNS)
    if before is None:
        rows = hub.execute(f"SELECT {cols} FROM agent_audit ORDER BY id DESC LIMIT ?", (limit + 1,)).fetchall()
    else:
        rows = hub.execute(f"SELECT {cols} FROM agent_audit WHERE id < ? ORDER BY id DESC LIMIT ?",
                           (before, limit + 1)).fetchall()
    items = [dict(r) for r in rows[:limit]]
    return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit else None}


class AuditError(Exception):
    pass


def _check_chain(hub) -> None:
    if not verify_chain(hub):
        raise AuditError("Activity log check failed. No entries were removed. Keep a copy of the database and review the log against a trusted backup.")


def prune(hub, keep_days: int) -> int:
    if not isinstance(keep_days, int) or isinstance(keep_days, bool) or keep_days < 0:
        raise ValueError("keep_days must be a whole number of days")
    with _LOCK:
        began = _begin(hub)
        try:
            _check_chain(hub)
            if keep_days == 0:
                if began:
                    hub.execute("COMMIT")
                return 0
            cutoff = _stamp(_clock() - timedelta(days=keep_days))
            rows = hub.execute("SELECT id, at, row_hash FROM agent_audit WHERE at < ? ORDER BY id", (cutoff,)).fetchall()
            if not rows:
                if began:
                    hub.execute("COMMIT")
                return 0
            last = dict(rows[-1])
            _set_checkpoint(hub, {"id": last["id"], "at": last["at"], "hash": last["row_hash"]})
            hub.execute("DELETE FROM agent_audit WHERE id <= ?", (last["id"],))
            remaining = _count(hub)
            newest = hub.execute("SELECT row_hash FROM agent_audit ORDER BY id DESC LIMIT 1").fetchone()
            _set_state(hub, newest["row_hash"] if newest else last["row_hash"], remaining)
            _check_chain(hub)
            if began:
                hub.execute("COMMIT")
            return len(rows)
        except BaseException:
            if began:
                hub.execute("ROLLBACK")
            raise
