
import base64
import binascii
import hashlib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .. import secretstore
from . import crypto, net, store
from . import SourceNotConfigured

SETUP_NAME = "MONEYHUB_SIMPLEFIN_SETUP_TOKEN"
ACCESS_NAME = "MONEYHUB_SIMPLEFIN_ACCESS_URL"
ENV = "simplefin"
HISTORY_DAYS = 730
OVERLAP_DAYS = 7


class SourceError(Exception):
    pass


def decode_token(token: str) -> str:
    raw = token.strip()
    if not raw or len(raw) > 4096 or any(c.isspace() for c in raw):
        raise SourceError("the SimpleFIN setup token is malformed")
    try:
        url = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise SourceError("the SimpleFIN setup token is not base64") from None
    if not url.startswith(("https://", "http://")):
        raise SourceError("the SimpleFIN setup token does not decode to a claim URL")
    return url


def item_id_for(access_url: str) -> str:
    base, _ = net.simplefin_parts(access_url)
    return "sfn_" + hashlib.sha256(base.encode()).hexdigest()[:16]


def _text(value, limit: int = 200) -> str | None:
    if value is None:
        return None
    return str(value).strip()[:limit] or None


def _day(epoch) -> date | None:
    try:
        ts = float(epoch)
        return datetime.fromtimestamp(ts, timezone.utc).date() if ts > 0 and not isinstance(epoch, bool) else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _rows(obj, key):
    rows = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise SourceError("SimpleFIN sent an incomplete response. Try syncing again.")
    return rows


def _amount(value) -> int:
    try:
        cents = store.cents(value)
    except (TypeError, ValueError, OverflowError):
        cents = None
    if isinstance(value, bool) or cents is None or not -(2**63) < cents < 2**63:
        raise SourceError("SimpleFIN sent an invalid amount. Try syncing again.")
    return cents


def _check_id(row):
    if not isinstance(row.get("id"), str) or not row["id"].strip():
        raise SourceError("SimpleFIN sent an incomplete response. Try syncing again.")


def parse_transaction(account: dict, t: dict, item_id: str) -> dict:
    _check_id(t)
    amount = _amount(t.get("amount"))
    day = _day(t.get("posted")) or _day(t.get("transacted_at"))
    if day is None:
        if t.get("posted") != 0 and t.get("pending") is not True:
            raise SourceError("SimpleFIN sent an invalid date. Try syncing again.")
        day = datetime.now(timezone.utc).date()
    return {"transaction_id": f"{account['id']}:{t['id']}", "account_id": account["id"], "item_id": item_id,
            "date": day.isoformat(), "authorized_date": None, "amount_cents": -amount,
            "currency": _text(account.get("currency"), 12), "name": _text(t.get("description")),
            "merchant_name": None, "pending": int(bool(t.get("pending")) or not t.get("posted")),
            "pending_transaction_id": None, "category_primary": None, "category_detailed": None,
            "payment_channel": None, "logo_url": None, "website": None}


def parse(payload: dict, item_id: str) -> dict:
    # SimpleFIN v1 and v2 put accounts at the top level. Some bridges
    # group them under connections instead. Never discard a second list.
    flat = "accounts" in payload
    rows = list(_rows(payload, "accounts")) if flat else []
    names = []
    if not flat or "connections" in payload:
        for conn in _rows(payload, "connections"):
            name = _text(conn.get("org_name") or conn.get("name"), 80)
            if name and name not in names:
                names.append(name)
            if not flat:
                rows.extend(_rows(conn, "accounts"))
            elif "accounts" in conn:
                raise SourceError("SimpleFIN sent conflicting account lists. Try syncing again.")

    accounts, txns, listed, seen = [], [], [], set()
    for a in rows:
        _check_id(a)
        if a["id"] in seen:
            raise SourceError("SimpleFIN repeated an account ID. Check your connections.")
        seen.add(a["id"])
        _amount(a.get("balance"))
        if a.get("available-balance") is not None:
            _amount(a["available-balance"])
        accounts.append({"account_id": a["id"], "name": _text(a.get("name")), "official_name": None,
                         "type": None, "subtype": None, "mask": None,
                         "balances": {"current": a["balance"], "available": a.get("available-balance"),
                                      "limit": None, "iso_currency_code": _text(a.get("currency"), 12)}})
        if "transactions" not in a:
            # A dated balance can stand alone. Omission says nothing about
            # pending charges, unlike an explicitly empty list.
            if (_day(a.get("balance-date")) is None or
                    any(not isinstance(a.get(k), str) or not a[k].strip() for k in ("name", "currency"))):
                raise SourceError("SimpleFIN sent an incomplete balance. Try syncing again.")
            continue
        listed.append(a["id"])
        for t in _rows(a, "transactions"):
            txns.append(parse_transaction(a, t, item_id))
    return {"accounts": accounts, "transactions": txns, "listed_accounts": listed,
            "institution": " + ".join(names)[:120] or None}


class SimpleFinSource:
    name = "simplefin"

    def __init__(self, secrets=None, cipher=None, store_cls=None):
        self._secrets, self._cipher = secrets, cipher
        self._store_cls = store_cls or store.Store

    def secrets(self):
        return self._secrets or secretstore.default_store()

    def cipher(self):
        if self._cipher is None:
            self._cipher = crypto.from_secrets(store=self._secrets)
        return self._cipher

    def open_store(self, cfg):
        path = Path(cfg.bank_db)
        return self._store_cls(path.parent, name=path.name)

    def access_url(self, st, row, direct) -> str:
        if direct:
            return direct
        if row:
            return self.cipher().decrypt(row[1])
        token = self.secrets().get(SETUP_NAME)
        if not token:
            raise SourceNotConfigured("simplefin: set MONEYHUB_SIMPLEFIN_SETUP_TOKEN or "
                                      "MONEYHUB_SIMPLEFIN_ACCESS_URL in the sync process")
        return net.simplefin_claim(decode_token(token))

    def sync(self, cfg) -> dict:
        direct = self.secrets().get(ACCESS_NAME)
        token = self.secrets().get(SETUP_NAME)
        if not direct and not token and not Path(cfg.bank_db).is_file():
            raise SourceNotConfigured("simplefin: set MONEYHUB_SIMPLEFIN_SETUP_TOKEN or "
                                      "MONEYHUB_SIMPLEFIN_ACCESS_URL in the sync process")
        st = self.open_store(cfg)
        try:
            if not direct and not token:
                from .setup import load
                direct = (load(st, self.cipher(), "simplefin") or {}).get("access_url")
            row = st.db.execute("SELECT item_id, token_item FROM items WHERE env=? ORDER BY item_id LIMIT 1",
                                (ENV,)).fetchone()
            item_id = item_id_for(direct) if direct else (row[0] if row else None)
            started = store.now()
            try:
                access = self.access_url(st, row, direct)
            except crypto.TokenError:
                st.record_run(item_id, started, False, None, "TOKEN_UNREADABLE")
                raise
            item_id = item_id or item_id_for(access)
            if not direct and not row:
                st.upsert_item(item_id, ENV, self.cipher().encrypt(access), None, None, None, None, None)
            end = datetime.now(timezone.utc).date()
            cur = st.cursor(item_id)
            try:
                start = date.fromisoformat(cur) - timedelta(days=OVERLAP_DAYS) if cur else end - timedelta(days=HISTORY_DAYS)
            except ValueError:
                start = end - timedelta(days=HISTORY_DAYS)
            try:
                payload = net.simplefin_get(access, "/accounts", {"start-date": start.isoformat(),
                                                                 "end-date": end.isoformat(), "pending": "1"})
            except net.NetError:
                st.record_run(item_id, started, False, None, "NETWORK")
                raise
            try:
                if payload.get("errlist") or payload.get("errors"):
                    raise SourceError("SimpleFIN reported an error. Try syncing again.")
                got = parse(payload, item_id)
            except SourceError:
                st.db.execute(
                    """INSERT INTO items(item_id, env, token_item, bank_last_failure) VALUES(?,?,?,?)
                       ON CONFLICT(item_id) DO UPDATE SET bank_last_failure=excluded.bank_last_failure""",
                    (item_id, ENV, self.cipher().encrypt(access), store.now()))
                st.record_run(item_id, started, False, None, "SIMPLEFIN_ERROR")
                raise
            known = {r[0] for r in st.db.execute("SELECT transaction_id FROM transactions WHERE item_id=?",
                                                 (item_id,))}
            added = [t for t in got["transactions"] if t["transaction_id"] not in known]
            modified = [t for t in got["transactions"] if t["transaction_id"] in known]
            payload_ids = {t["transaction_id"] for t in got["transactions"]}
            account_ids = got["listed_accounts"]
            if account_ids:
                marks = ",".join("?" * len(account_ids))
                removed = [r[0] for r in st.db.execute(
                    "SELECT transaction_id FROM transactions WHERE item_id=? AND pending=1 AND date>=?"
                    f" AND account_id IN ({marks})",
                    (item_id, start.isoformat(), *account_ids)) if r[0] not in payload_ids]
            else:
                removed = []
            fetched = store.now()
            st.upsert_item(item_id, ENV, self.cipher().encrypt(access), None, got["institution"], None, fetched, None)
            st.upsert_accounts(item_id, got["accounts"], fetched)
            # Keep the shared history window open when an account only reported a balance.
            cursor = end.isoformat() if len(account_ids) == len(got["accounts"]) else cur
            counts = st.apply_sync(item_id, added, modified, removed, cursor, replace=False)
            st.record_run(item_id, started, True, counts, None)
            return counts
        finally:
            st.close()
