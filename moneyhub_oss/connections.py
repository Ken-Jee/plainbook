from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import hubdb

LINK_DIR = "link"
MODES = ("add_accounts", "add_bank", "reconnect")
OPEN_STATES = ("requested", "preparing", "ready", "exchanging", "syncing")
DONE_STATES = ("done", "failed", "cancelled", "expired")
HELPER_START_S = 120
PUBLIC_TOKEN_RE = re.compile(r"^public-(sandbox|production)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
ID_RE = re.compile(r"^lr_[0-9]{8}T[0-9]{6}_[0-9a-f]{4}$")
ERROR_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")
TRIAL_ITEMS = 10

COST_SOURCES = [{"url": "https://plaid.com/docs/account/billing/", "fetched_at": "2026-10-11T04:20:55Z"},
                {"url": "https://plaid.com/docs/link/update-mode/", "fetched_at": "2026-10-11T04:20:55Z"},
                {"url": "https://plaid.com/pricing/", "fetched_at": "2026-10-11T04:20:56Z"}]


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def opaque(prefix: str, raw: str) -> str:
    return f"{prefix}_{hashlib.sha256(('mh:' + (raw or '')).encode()).hexdigest()[:8]}"


def link_dir(data_dir: Path) -> Path:
    d = Path(data_dir) / LINK_DIR
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_json(path: Path, payload: dict) -> None:
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(payload, fh)
    os.replace(tmp, path)


def read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


COST_SETTING = "plaid.cost"
PLANS = ("trial", "paid")
NOT_CONFIRMED = ("Cost not confirmed yet: your Plaid plan and how many bank connections it has used are not recorded, so Add a "
                 "bank stays off. Adding accounts at a bank you already connected is free.")


def recorded_plan(conn) -> dict | None:
    raw = hubdb.get_setting(conn, COST_SETTING)
    try:
        rec = json.loads(raw) if raw else None
    except ValueError:
        return None
    if not isinstance(rec, dict) or rec.get("plaid_plan") not in PLANS or not isinstance(rec.get("recorded_at"), str):
        return None
    used = rec.get("production_items_used")
    if not isinstance(used, int) or isinstance(used, bool) or not 0 <= used <= 1000:
        return None
    return rec


def items_used(conn, rec: dict, store_items: int) -> int:
    added = conn.execute("SELECT count(*) FROM link_requests WHERE mode='add_bank' AND state='done' AND requested_at > ?",
                         (rec["recorded_at"],)).fetchone()[0]
    return max(rec["production_items_used"] + added, store_items)


def cost(rec: dict | None, used: int) -> dict:
    add_accounts = {"monthly_cents": 0, "available": True, "text": "Free: adds accounts to the bank you already connected (no new connection)."}
    if rec is None:
        add_bank = {"confirmed": False, "available": False, "monthly_cents": None, "plan": None, "items_used": None,
                    "items_limit": TRIAL_ITEMS, "label": "Cost not confirmed yet", "text": NOT_CONFIRMED}
    elif rec["plaid_plan"] == "trial" and used < TRIAL_ITEMS:
        add_bank = {"confirmed": True, "available": True, "monthly_cents": 0, "plan": "trial", "items_used": used, "items_limit": TRIAL_ITEMS,
                    "label": f"free on the Trial plan · {used} of {TRIAL_ITEMS} used",
                    "text": (f"Free on your Plaid Trial plan; uses 1 of {TRIAL_ITEMS} bank connections ({used} used; lifetime, removing one "
                             "does not free a slot). After that, Plaid's paid plan bills each bank monthly at a price shown only in the Plaid dashboard.")}
    elif rec["plaid_plan"] == "trial":
        add_bank = {"confirmed": True, "available": False, "monthly_cents": None, "plan": "trial", "items_used": used, "items_limit": TRIAL_ITEMS,
                    "label": f"all {TRIAL_ITEMS} Trial connections used",
                    "text": (f"All {TRIAL_ITEMS} Trial connections are used: a new bank needs Plaid's paid plan, billed monthly per bank "
                             "at a price shown only in the Plaid dashboard. That is your decision, outside this app.")}
    else:
        add_bank = {"confirmed": True, "available": True, "monthly_cents": None, "plan": "paid", "items_used": used, "items_limit": None,
                    "label": "billed monthly by Plaid",
                    "text": ("Plaid bills each bank connection monthly on your paid plan, at the price shown in your Plaid dashboard. "
                             "This adds one more.")}
    add_bank["after_trial_monthly_cents"] = None
    add_bank["recorded_at"] = rec["recorded_at"] if rec else None
    return {"add_accounts": add_accounts, "add_bank": add_bank, "sources": COST_SOURCES}


def current_cost(conn, items: list[dict]) -> dict:
    rec = recorded_plan(conn)
    used = items_used(conn, rec, sum(1 for it in items if it.get("env") == "production")) if rec else 0
    return cost(rec, used)


def _age_text(iso: str | None) -> str:
    if not iso:
        return "Not synced yet"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "Synced"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    h = (_now() - dt).total_seconds() / 3600
    if h < 1:
        return "Synced just now"
    return f"Synced {h:.0f} h ago" if h < 48 else f"Synced {h / 24:.0f} days ago"


def institutions(items: list[dict], accounts: list[dict], syncing: bool) -> list[dict]:
    out = []
    for it in items:
        err = it.get("item_error_code") or (it.get("last_error_code") if it.get("last_sync_ok") == 0 else None)
        as_of = it.get("bank_last_success") or it.get("last_sync_at")
        if syncing:
            status, text = "syncing", "Syncing…"
        elif err:
            status, text = "needs_attention", "Needs your attention" if err == "ITEM_LOGIN_REQUIRED" else "Last sync failed"
        else:
            status, text = "ok", _age_text(as_of)
        accts = [{"id": opaque("a", a["account_id"]), "name": a.get("name"), "type": a.get("type"), "subtype": a.get("subtype"),
                  "mask": a.get("mask"), "balance_cents": a.get("current_cents"), "available_cents": a.get("available_cents"),
                  "limit_cents": a.get("limit_cents"), "as_of": a.get("fetched_at")}
                 for a in accounts if a.get("item_id") == it["item_id"]]
        out.append({"id": opaque("c", it["item_id"]), "name": it.get("institution_name") or "Your bank", "status": status,
                    "status_text": text, "as_of": as_of, "error_code": err,
                    "actions": ["reconnect"] if err == "ITEM_LOGIN_REQUIRED" else ["add_accounts"], "accounts": accts})
    return out


def _latest(conn) -> dict | None:
    row = conn.execute("SELECT * FROM link_requests ORDER BY requested_at DESC, id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def session(conn, data_dir: Path) -> dict:
    req = _latest(conn)
    if not req:
        return {"state": "idle"}
    st = read_json(link_dir(data_dir) / "state.json") or {}
    out = {"id": req["id"], "mode": req["mode"], "institution": req.get("institution"), "state": req["state"], "message": None, "error": req.get("error"),
           "result": json.loads(req["result"]) if req.get("result") else None, "updated_at": req["updated_at"]}
    if st.get("id") == req["id"]:
        for k in ("state", "message", "error", "result", "expires_at", "updated_at"):
            if st.get(k) is not None:
                out[k] = st[k]
        if out["state"] == "ready" and isinstance(st.get("link_token"), str):
            out["link_token"] = st["link_token"]
    now = _now()
    if out["state"] == "requested":
        if (now - datetime.fromisoformat(req["requested_at"])).total_seconds() > HELPER_START_S:
            out.update(state="failed", error="the connection helper did not start")
    elif out["state"] == "ready" and out.get("expires_at"):
        try:
            if datetime.fromisoformat(out["expires_at"]) < now:
                out.pop("link_token", None)
                out.update(state="expired", error="the Plaid window closed; start again")
        except ValueError:
            pass
    if out["state"] != "ready":
        out.pop("link_token", None)
    if out["state"] != req["state"] and out["state"] in DONE_STATES:
        conn.execute("UPDATE link_requests SET state=?, error=?, result=?, updated_at=? WHERE id=?",
                     (out["state"], (out.get("error") or None) and str(out["error"])[:200],
                      json.dumps(out["result"]) if isinstance(out.get("result"), dict) else None, now.isoformat(), req["id"]))
    return out


class LinkError(Exception):
    def __init__(self, status: int, message: str, link: dict | None = None):
        super().__init__(message)
        self.status, self.message, self.link = status, message, link


def request(conn, data_dir: Path, items: list[dict], body: dict, helper: bool) -> dict:
    if not helper:
        raise LinkError(503, "connections are not set up on the server yet")
    mode = body.get("mode")
    if mode not in MODES:
        raise LinkError(400, "mode must be add_accounts, add_bank or reconnect")
    cur = session(conn, data_dir)
    if cur["state"] in OPEN_STATES:
        raise LinkError(409, "a connection is already in progress", cur)
    item = institution = None
    cost_at = cost_text = None
    if mode == "add_bank":
        if body.get("confirm_cost") is not True:
            raise LinkError(400, "confirm the cost first")
        cost_text = body.get("cost_text")
        if not isinstance(cost_text, str) or not cost_text.strip() or len(cost_text) > 600:
            raise LinkError(400, "cost_text: the cost sentence the screen showed")
        served = current_cost(conn, items)["add_bank"]
        if not served["confirmed"]:
            raise LinkError(409, "the cost of a new bank is not confirmed yet")
        if not served["available"]:
            raise LinkError(409, served["text"])
        if cost_text != served["text"]:
            raise LinkError(409, "the cost changed; read it again")
        cost_at = _now().isoformat()
    else:
        want = body.get("institution")
        if want is not None and not isinstance(want, str):
            raise LinkError(400, "bad institution")
        pick = [it for it in items if want in (None, opaque("c", it["item_id"]))]
        if not pick:
            raise LinkError(404, "no such bank connection")
        if len(pick) > 1:
            raise LinkError(400, "institution required: more than one bank is connected")
        item, institution = pick[0]["item_id"], opaque("c", pick[0]["item_id"])
    now = _now()
    rid = f"lr_{now:%Y%m%dT%H%M%S}_{secrets.token_hex(2)}"
    conn.execute("INSERT INTO link_requests(id, mode, institution, requested_at, cost_confirmed_at, cost_text, state, updated_at) "
                 "VALUES(?,?,?,?,?,?,?,?)", (rid, mode, institution, now.isoformat(), cost_at, cost_text, "requested", now.isoformat()))
    d = link_dir(data_dir)
    for stale in ("result.json", "exit.json"):
        try:
            (d / stale).unlink()
        except FileNotFoundError:
            pass
    write_json(d / "request.json", {"id": rid, "mode": mode, "item_id": item, "requested_at": now.isoformat(),
                                    "cost_confirmed_at": cost_at, "cost_text": cost_text})
    return session(conn, data_dir)


def _open(conn, data_dir: Path, rid: str) -> dict:
    if not isinstance(rid, str) or not ID_RE.fullmatch(rid):
        raise LinkError(404, "no such link session")
    cur = session(conn, data_dir)
    if cur.get("id") != rid:
        raise LinkError(404, "no such link session")
    return cur


def result(conn, data_dir: Path, rid: str, body: dict) -> dict:
    cur = _open(conn, data_dir, rid)
    if cur["state"] != "ready":
        raise LinkError(409, "this connection is not waiting for Plaid", cur)
    token = body.get("public_token")
    if not isinstance(token, str) or not PUBLIC_TOKEN_RE.fullmatch(token):
        raise LinkError(400, "bad public_token")
    inst = body.get("institution") if isinstance(body.get("institution"), dict) else {}
    accts = body.get("accounts") if isinstance(body.get("accounts"), list) else []
    clean = [{k: str(a.get(k))[:40] for k in ("name", "mask", "type", "subtype") if a.get(k) is not None}
             for a in accts[:50] if isinstance(a, dict)]
    iid = inst.get("institution_id")
    write_json(link_dir(data_dir) / "result.json", {
        "id": rid, "public_token": token, "accounts": clean,
        "institution_id": iid if isinstance(iid, str) and re.fullmatch(r"ins_[0-9]{1,12}", iid) else None,
        "institution_name": str(inst.get("name"))[:80] if inst.get("name") else None})
    return session(conn, data_dir)


def exit_(conn, data_dir: Path, rid: str, body: dict) -> dict:
    cur = _open(conn, data_dir, rid)
    if cur["state"] not in OPEN_STATES:
        return cur
    code = body.get("error_code")
    if code is not None and (not isinstance(code, str) or not ERROR_CODE_RE.fullmatch(code)):
        raise LinkError(400, "bad error_code")
    write_json(link_dir(data_dir) / "exit.json", {"id": rid, "error_code": code})
    return session(conn, data_dir)
