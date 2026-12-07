from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from .. import hubdb
from . import scopes as scopes_mod

PREFIX = "mha_"
LABEL_MAX = 40
DEFAULT_TTL_DAYS = 30


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _stamp(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def _expired(stamp: str) -> bool:
    try:
        when = datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= when


def _public(row, **over) -> dict:
    out = {"id": row["id"], "label": row["label"], "scopes": scopes_mod.from_json(row["scopes_json"]),
           "created_at": row["created_at"], "expires_at": row["expires_at"], "last_used_at": row["last_used_at"],
           "revoked_at": row["revoked_at"]}
    out.update(over)
    return out


def issue(hub, label: str, scopes=(), ttl_days: int | None = DEFAULT_TTL_DAYS) -> dict:
    text = (label or "").strip()
    if not text:
        raise ValueError("label required")
    if len(text) > LABEL_MAX:
        raise ValueError(f"label is longer than {LABEL_MAX} characters")
    grant = scopes if isinstance(scopes, scopes_mod.Grant) else scopes_mod.Grant.of(*scopes)
    parsed = []
    for scope in grant.scopes:
        scopes_mod.guard_meta(scope.data_type)
        parsed.append(scopes_mod.parse(scope))
    for data_type, mode in grant.allowed:
        scopes_mod.guard_meta(data_type)
        scopes_mod.parse(scopes_mod.Scope(data_type, mode))
    grant = scopes_mod.Grant(allowed=grant.allowed, scopes=tuple(parsed))
    if ttl_days is None:
        expires_at = None
    else:
        if not isinstance(ttl_days, int) or isinstance(ttl_days, bool) or ttl_days <= 0:
            raise ValueError("ttl_days must be a positive whole number of days, or None")
        expires_at = _stamp(datetime.now(timezone.utc) + timedelta(days=ttl_days))
    raw = PREFIX + secrets.token_urlsafe(32)
    created_at = hubdb.now()
    tid = hub.execute("INSERT INTO agent_tokens(label, token_hash, scopes_json, created_at, expires_at) VALUES(?,?,?,?,?)",
                      (text, _hash(raw), scopes_mod.to_json(grant), created_at, expires_at)).lastrowid
    return {"id": tid, "label": text, "token": raw, "scopes": grant, "created_at": created_at,
            "expires_at": expires_at, "shown_once": True}


def verify(hub, raw: str | None) -> dict | None:
    if not isinstance(raw, str) or not raw:
        return None
    want = _hash(raw)
    row = hub.execute("SELECT * FROM agent_tokens WHERE token_hash=?", (want,)).fetchone()
    if row is None or not hmac.compare_digest(row["token_hash"], want):
        return None
    if row["revoked_at"]:
        return None
    if row["expires_at"] and _expired(row["expires_at"]):
        return None
    used_at = hubdb.now()
    hub.execute("UPDATE agent_tokens SET last_used_at=? WHERE id=?", (used_at, row["id"]))
    return _public(row, last_used_at=used_at)


def revoke(hub, token_id: int) -> dict:
    row = hub.execute("SELECT id, revoked_at FROM agent_tokens WHERE id=?", (token_id,)).fetchone()
    if row is None:
        raise KeyError(f"no agent token {token_id}")
    stamp = row["revoked_at"] or hubdb.now()
    hub.execute("UPDATE agent_tokens SET revoked_at=? WHERE id=?", (stamp, token_id))
    return {"id": token_id, "revoked_at": stamp}


def list(hub) -> list[dict]:
    return [_public(r) for r in hub.execute(
        "SELECT * FROM agent_tokens ORDER BY id").fetchall()]
