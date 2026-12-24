from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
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


MAX_STATE_FILE = 64 * 1024


def read_json(path: Path) -> dict | None:
    """A small JSON object written by another process: a regular file (links refused, a FIFO never
    waited on) of at most 64 KB (see views::json::read_state)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            raw = fh.read(MAX_STATE_FILE + 1)
        data = json.loads(raw) if len(raw) <= MAX_STATE_FILE else None
    except (OSError, ValueError, RecursionError):  # RecursionError: deeply nested JSON
        return None
    return data if isinstance(data, dict) and _depth(data) <= MAX_DEPTH else None


MAX_DEPTH = 128  # serde_json's nesting limit; newer Pythons parse deeper without a RecursionError


def _depth(v: object) -> int:
    deepest, todo = 0, [(v, 1)]
    while todo:
        v, d = todo.pop()
        if isinstance(v, (dict, list)):
            deepest = max(deepest, d)
            todo.extend((x, d + 1) for x in (v.values() if isinstance(v, dict) else v))
    return deepest


COST_SETTING = "plaid.cost"
PLANS = ("trial", "paid", "unknown")
# The plans Add a bank offers, in screen order, and how each bills. "paid" is the CLI's older name for any paid plan.
PLAN_NAMES = ("trial", "pay-as-you-go", "growth", "custom", "unknown")
PLAN_KIND = {"trial": "trial", "pay-as-you-go": "paid", "growth": "paid", "custom": "paid", "unknown": "unknown", "paid": "paid"}
NOT_CONFIRMED = ("Your Plaid plan is not recorded yet, so the cost of another bank is not known. Add a bank asks for your plan "
                 "first. Adding accounts at a bank you already connected is free.")
UNKNOWN_PLAN = ("We can't estimate what Plaid will charge for another bank because your plan isn't known. Check your Plaid "
                "dashboard for the price.")


def plan_record(name: str, used: int) -> dict:
    return {"plaid_plan": PLAN_KIND[name], "plan_name": name, "production_items_used": used, "recorded_at": _now().isoformat()}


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
    kind = rec["plaid_plan"] if rec else None
    if kind is None:
        add_bank = {"confirmed": False, "available": False, "monthly_cents": None, "plan": None, "items_used": None,
                    "items_limit": TRIAL_ITEMS, "label": "Choose your Plaid plan", "text": NOT_CONFIRMED}
    elif kind == "trial" and used < TRIAL_ITEMS:
        add_bank = {"confirmed": True, "available": True, "monthly_cents": 0, "plan": "trial", "items_used": used, "items_limit": TRIAL_ITEMS,
                    "label": f"free on the Trial plan · {used} of {TRIAL_ITEMS} used",
                    "text": (f"Free on your Plaid Trial plan; uses 1 of {TRIAL_ITEMS} bank connections ({used} used; lifetime, removing one "
                             "does not free a slot). After that, Plaid's paid plan bills each bank monthly at a price shown only in the Plaid dashboard.")}
    elif kind == "trial":
        add_bank = {"confirmed": True, "available": False, "monthly_cents": None, "plan": "trial", "items_used": used, "items_limit": TRIAL_ITEMS,
                    "label": f"all {TRIAL_ITEMS} Trial connections used",
                    "text": (f"All {TRIAL_ITEMS} Trial connections are used: a new bank needs Plaid's paid plan, billed monthly per bank "
                             "at a price shown only in the Plaid dashboard. That is your decision, outside this app.")}
    elif kind == "unknown":
        add_bank = {"confirmed": False, "available": True, "monthly_cents": None, "plan": "unknown", "items_used": used, "items_limit": None,
                    "label": "plan not known · cost can't be estimated", "text": UNKNOWN_PLAN}
    else:
        add_bank = {"confirmed": True, "available": True, "monthly_cents": None, "plan": "paid", "items_used": used, "items_limit": None,
                    "label": "billed monthly by Plaid",
                    "text": ("Plaid bills each bank connection monthly on your paid plan, at the price shown in your Plaid dashboard. "
                             "This adds one more.")}
    name = rec.get("plan_name") if rec else None
    add_bank["plan_name"] = name if isinstance(name, str) and PLAN_KIND.get(name) == kind else kind
    add_bank["after_trial_monthly_cents"] = None
    add_bank["recorded_at"] = rec["recorded_at"] if rec else None
    return {"add_accounts": add_accounts, "add_bank": add_bank, "sources": COST_SOURCES}


def current_cost(conn, items: list[dict]) -> dict:
    rec = recorded_plan(conn)
    used = items_used(conn, rec, sum(1 for it in items if it.get("env") == "production")) if rec else 0
    return cost(rec, used)


def save_plan(conn, items: list[dict], body: dict) -> dict:
    """Records the Plaid plan the owner picked; the answer is the cost Add a bank shows next."""
    name = body.get("plan")
    if not isinstance(name, str) or name not in PLAN_NAMES:
        raise LinkError(400, "plan must be trial, pay-as-you-go, growth, custom or unknown")
    used = body.get("items_used")
    if used is None and name != "trial":
        used = 0
    if not isinstance(used, int) or isinstance(used, bool) or not 0 <= used <= 1000:
        raise LinkError(400, "items_used: the banks already connected on this Plaid account, 0 to 1000")
    hubdb.set_setting(conn, COST_SETTING, json.dumps(plan_record(name, used)))
    return current_cost(conn, items)


def _age_text(iso: str | None) -> str:
    if not iso:
        return "Not synced yet"
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return "Sync time unknown"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    h = (_now() - dt).total_seconds() / 3600
    if h < 1:
        return "Just now"
    if h < 48:
        n = f"{h:.0f}"
        return "1 hour ago" if n == "1" else f"{n} hours ago"
    return f"{h / 24:.0f} days ago"


def institutions(items: list[dict], accounts: list[dict], syncing: bool) -> list[dict]:
    out = []
    for it in items:
        err = it.get("item_error_code") or (it.get("last_error_code") if it.get("last_sync_ok") == 0 else None)
        as_of = it.get("bank_last_success") or it.get("last_sync_at")
        if syncing:
            status, text = "syncing", "Syncing…"
        elif err:
            status, text = "needs_attention", "Needs attention" if err in ("ITEM_LOGIN_REQUIRED", "SIMPLEFIN_BANK_ERROR") else "Sync failed"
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


def _last4(text) -> str | None:
    """The four digits a text ends in: "Checking (1234)" or a whole account number."""
    found = re.search(r"([0-9]{4})[\W_]*$", text or "")
    return found and found[1]


def _banks(name) -> set[str]:
    """"TD Bank, N.A. + Chase" is the banks "td" and "chase". One SimpleFIN connection can hold several."""
    banks = {"".join(w for w in re.split(r"[\W_]+", bank.lower()) if w not in ("bank", "the", "n", "a", "na")) for bank in (name or "").split(" + ")}
    return banks - {"", "importedstatement"}


def same_accounts(accounts: list[dict], items: list[dict]) -> list[dict]:
    """Accounts that may have come in twice: over two connections, or by a connection and a file."""
    seen, out = [], []
    by_id = {i["item_id"]: i for i in items}

    def differ(a: dict, b: dict, key: str) -> bool:
        pair = {a.get(key) or "", b.get(key) or ""}
        return len(pair) > 1 and not pair & {"", "unknown"}
    for b in accounts:
        item = by_id.get(b.get("item_id"))
        if b.get("currency_excluded") or not item:
            continue
        # A file import names an account by its number when the file has no name for it.
        number = b["account_id"] if item["env"] == "file" and not b["account_id"].startswith("file_") else ""
        four = next(filter(None, map(_last4, (b.get("mask"), b.get("name"), b.get("official_name"), number))), None)
        if not four:
            continue
        banks = _banks(item["institution_name"])
        for a, ours, other in seen:
            # A bank linked again inside SimpleFIN stays in the same connection, with a new ID for each account.
            linked = item["env"] == "simplefin" and a["name"] == b["name"] if a["item_id"] == b["item_id"] else ours & banks
            if linked and other == four and not differ(a, b, "type") and not differ(a, b, "subtype"):
                out.append({"last4": four, "account_ids": [a["account_id"], b["account_id"]], "names": [a["name"], b["name"]]})
                break
        seen.append((b, banks, four))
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
            out.update(state="failed", error="the sync helper did not start")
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


HELPER_FRESH_S = 90
NOT_RUNNING = "the sync helper is not running; start it and try again"


BANK_KEY_DOCKER = "docker compose exec sync plainbook bank-key --show"
BANK_KEY_LOCAL = "plainbook bank-key --show"


def helper_dir() -> Path:
    """Where the sync helper publishes helper.json (see views::status::helper_dir)."""
    got = os.environ.get("MONEYHUB_HELPER_DIR")
    return Path(got).expanduser() if got else Path.home() / ".config" / "plainbook" / "helper"


def helper(conn, data_dir: Path, flag: bool) -> dict:
    """The sync helper as its heartbeat file shows it (see views::status::helper)."""
    file = read_json(helper_dir() / "helper.json")
    if file is None:
        return {"installed": flag, "running": None, "heartbeat_at": None, "public_key": None, "nonce": None,
                "sources": {}, "bank_key": None}
    try:
        at = datetime.fromisoformat(file.get("heartbeat_at"))
        running = abs((_now() - at).total_seconds()) <= HELPER_FRESH_S
    except (TypeError, ValueError):
        running = False
    key = file.get("bank_key") if isinstance(file.get("bank_key"), dict) else {}
    fingerprint = key.get("fingerprint")
    bank_key = None
    command = BANK_KEY_DOCKER if key.get("docker") is True else BANK_KEY_LOCAL
    if running and key.get("missing") is True:
        bank_key = {"fingerprint": None, "missing": True, "command": command, "saved": False, "code_at": code_at(key)}
    elif running and isinstance(fingerprint, str) and re.fullmatch(r"[0-9a-f]{12}", fingerprint):
        kept = code_at(key)
        # The helper lists only a recovery code copy it made itself (see sources/pairing.py), sent only after the
        # owner said they kept the code. Or the owner copied the key file with the server command.
        saved = hubdb.get_setting(conn, "bank_key.saved") == fingerprint or kept is not None
        bank_key = {"fingerprint": fingerprint, "missing": False, "command": command, "saved": saved, "code_at": kept}
    given = file.get("sources") if isinstance(file.get("sources"), dict) else {}
    sources = {k: given.get(k) if given.get(k) in ("env", "app") else None for k in ("simplefin", "plaid")}

    def live(name):
        v = file.get(name)
        return v if running and isinstance(v, str) and len(v) <= 128 else None
    return {"installed": True, "running": running, "heartbeat_at": file.get("heartbeat_at"),
            "public_key": live("public_key"), "nonce": live("nonce"), "sources": sources, "bank_key": bank_key}


def code_at(key: dict) -> str | None:
    """When the helper saved the recovery code copy it lists, or None."""
    at = key.get("code_at")
    return at if isinstance(at, str) and 0 < len(at) <= 40 else None


def setup(conn, data_dir: Path, body: dict, flag: bool) -> dict:
    from .sources import setup as sealed
    kind = body.get("source")
    if kind not in sealed.KINDS + sealed.KEY_REQUESTS:
        raise LinkError(400, "source must be simplefin or plaid")
    has_sealed, plain = "sealed" in body, body.get("plain")
    if kind in sealed.KEY_REQUESTS and not (has_sealed and "plain" not in body):
        # The bank key's copies are locked by the browser only: the web server never sees a recovery code.
        raise LinkError(400, "your browser must lock this itself; open Plainbook over https")
    if has_sealed and "plain" not in body:
        try:
            sealed.check(body["sealed"])
        except sealed.SetupError as e:
            raise LinkError(e.status, str(e)) from None
        text = None
    elif not has_sealed and isinstance(plain, dict) and len(plain) <= 8 \
            and all(isinstance(v, str) and len(v.encode()) <= 4096 for v in plain.values()):
        text = ""
    else:
        raise LinkError(400, "send the keys sealed, or as plain text to seal on the server")
    h = helper(conn, data_dir, flag)
    if h["running"] is not True:
        raise LinkError(503, NOT_RUNNING)
    if h["sources"].get(kind) == "env":
        raise LinkError(409, "set by server settings")
    d = link_dir(data_dir)
    waiting = re.compile(r"(?:setup-([0-9a-f]{32})\.json|\.claimed-([0-9a-f]{32}))")
    if sum(1 for p in d.iterdir() if waiting.fullmatch(p.name)) >= sealed.MAX_PENDING:
        raise LinkError(429, "Too many keys are waiting for the sync helper. Try again in a minute.")
    if text is not None:
        text = json.dumps({"nonce": h["nonce"], **plain}, separators=(",", ":"), ensure_ascii=False)
        if len(text.encode()) > sealed.MAX_PLAIN:
            raise LinkError(413, "the keys are too large")
    blob, by = (body["sealed"], "browser") if text is None else (sealed.seal(h["public_key"] or "", text), "server")
    rid = secrets.token_hex(16)
    write_json(d / f"setup-{rid}.json", {"id": rid, "source": kind, "sealed": blob, "sealed_by": by,
                                                             "requested_at": _now().isoformat()})
    return {"id": rid, "source": kind, "state": "waiting", "sealed_by": by, "error": None}


def setup_status(data_dir: Path, rid: str | None) -> dict:
    if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{32}", rid):
        raise LinkError(404, "no such setup request")
    d = Path(data_dir) / "link"
    for name, waiting in ((f"setup-{rid}.result.json", False), (f"setup-{rid}.json", True), (f".claimed-{rid}", True)):
        got = read_json(d / name)
        if got is not None:
            if not waiting:
                (d / name).unlink(missing_ok=True)  # read once: the browser stops asking after an answer
            return {"id": rid, "source": got.get("source"), "state": "waiting" if waiting else got.get("state"),
                    "error": None if waiting else got.get("error")}
    raise LinkError(404, "no such setup request")


def bank_key_saved(conn, data_dir: Path, body: dict, flag: bool) -> dict:
    current = (helper(conn, data_dir, flag)["bank_key"] or {}).get("fingerprint")
    if not current or body.get("fingerprint") != current:
        raise LinkError(409, "the bank key changed; look at it again")
    hubdb.set_setting(conn, "bank_key.saved", current)
    return helper(conn, data_dir, flag)


def request(conn, data_dir: Path, items: list[dict], body: dict, flag: bool) -> dict:
    h = helper(conn, data_dir, flag)
    if not h["installed"]:
        raise LinkError(503, "connections are not set up on the server yet")
    if h["running"] is False:
        raise LinkError(503, NOT_RUNNING)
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
        if served["plan"] is None:
            raise LinkError(409, "choose your Plaid plan first")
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
