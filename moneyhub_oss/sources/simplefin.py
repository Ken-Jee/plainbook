
import base64
import binascii
import hashlib
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .. import engine, secretstore
from . import crypto, net, redact, store
from . import SourceNotConfigured

SETUP_NAME = "MONEYHUB_SIMPLEFIN_SETUP_TOKEN"
ACCESS_NAME = "MONEYHUB_SIMPLEFIN_ACCESS_URL"
ENV = "simplefin"
HISTORY_DAYS = 730
OVERLAP_DAYS = 7
# SimpleFIN recommends 45 days at most in one request: over that it adds a notice, and it may refuse.
WINDOW_DAYS = 44
# A hold the bank still lists after this long no longer widens the request.
HOLD_DAYS = 80
# Two years take 17 requests and SimpleFIN allows 24 a day. A new account gets 13 months at once and the rest over
# the next syncs. The last ten of a day are kept for new charges, so ten more syncs still work.
FIRST_REQUESTS, LATER_REQUESTS = 9, 5
DAY_REQUESTS, KEPT_REQUESTS = store.DAY_REQUESTS, 10
# A charge can take the place of a hold this many days later.
FOLLOW_DAYS = 90
# One that comes at a later sync than the one the hold went at must post within this many days of that.
LATE_DAYS = 7
SAVED = " Your saved data is unchanged."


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


def _own_day(epoch) -> str:
    """The day it was here, when that time has passed and the UTC day is a later one; else empty. A time on the
    exact hour is a whole day, stamped at midnight or noon somewhere, so its UTC day stands."""
    day = _day(epoch)
    if day is None or float(epoch) % 3600 == 0 or float(epoch) > datetime.now(timezone.utc).timestamp():
        return ""
    own = datetime.fromtimestamp(float(epoch)).date()
    return own.isoformat() if own < day else ""


def stored_day(t: dict, before: str | None, today: str) -> str:
    """The day to save: never one after today here for a time that has passed. A charge saved with the day it was
    here keeps it, and one the bank gives no day keeps the day it was first seen, so neither moves later."""
    if t["own_day"] is None:
        return min(before if _saved_day(before) else today, today)
    return t["own_day"] if t["own_day"] and (t["date"] > today or before == t["own_day"]) else t["date"]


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
    at = "posted" if _day(t.get("posted")) else "transacted_at"
    day, own, bought = _day(t.get(at)), _own_day(t.get(at)), _day(t.get("transacted_at"))
    if day is None:
        if t.get("posted") != 0 and t.get("pending") is not True:
            raise SourceError("SimpleFIN sent an invalid date. Try syncing again.")
        day, own = datetime.now(timezone.utc).date(), None
    pending = bool(t.get("pending")) or not t.get("posted")
    purchase = (_own_day(t["transacted_at"]) or bought.isoformat()) if bought and bought <= day else None
    if pending and own:
        # A hold keeps its UTC day here: the charge it becomes is found by that day.
        purchase = day.isoformat()
    return {"transaction_id": f"{account['id']}:{t['id']}", "account_id": account["id"], "item_id": item_id,
            "date": day.isoformat(), "amount_cents": -amount, "own_day": own,
            "authorized_date": purchase,
            "currency": _text(account.get("currency"), 12), "name": _text(t.get("description")),
            "merchant_name": None, "pending": int(pending),
            "pending_transaction_id": None, "category_primary": None, "category_detailed": None,
            "payment_channel": None, "logo_url": None, "website": None,
            "bought": str(bought or "")}


def _account(a, item_id: str) -> tuple[dict, list[dict]]:
    """One account and its transactions. Some banks leave the list out instead of sending an empty one."""
    _check_id(a)
    _amount(a.get("balance"))
    if a.get("available-balance") is not None:
        _amount(a["available-balance"])
    account = {"account_id": a["id"], "name": _text(a.get("name")), "official_name": None,
               "type": None, "subtype": None, "mask": None,
               "balances": {"current": a["balance"], "available": a.get("available-balance"),
                            "limit": None, "iso_currency_code": _text(a.get("currency"), 12)},
               "conn_id": a.get("conn_id"), "balance_date": str(_day(a.get("balance-date")) or "")}
    if "transactions" in a:
        return account, [parse_transaction(a, t, item_id) for t in _rows(a, "transactions")]
    if (_day(a.get("balance-date")) is None or
            any(not isinstance(a.get(k), str) or not a[k].strip() for k in ("name", "currency"))):
        raise SourceError("SimpleFIN sent an incomplete balance. Try syncing again.")
    return account, []


def _list(obj, key) -> list:
    rows = obj.get(key) if isinstance(obj, dict) else None
    if not isinstance(rows, list):
        raise SourceError("SimpleFIN sent an incomplete response. Try syncing again.")
    return rows


def parse(payload: dict, item_id: str) -> dict:
    """The accounts that can be read. One that can't is left out whole and named in `unread`, unless nothing is left."""
    # SimpleFIN v1 and v2 put accounts at the top level. Some bridges
    # group them under connections instead. Never discard a second list.
    flat = "accounts" in payload
    rows = list(_list(payload, "accounts")) if flat else []
    names, unread, problem = [], [], None
    if not flat or "connections" in payload:
        for conn in _list(payload, "connections"):
            c = conn if isinstance(conn, dict) else {}
            name = _text(c.get("org_name") or c.get("name"), 80)
            if name and name not in names:
                names.append(name)
            if flat and "accounts" in c:
                raise SourceError("SimpleFIN sent conflicting account lists. Try syncing again.")
            if not flat:
                try:
                    rows.extend({"conn_id": c.get("conn_id"), **a} if isinstance(a, dict) else a for a in _list(c, "accounts"))
                except SourceError as exc:
                    problem = problem or exc
                    unread.append({"account_id": None, "conn_id": c.get("conn_id"), "name": name})

    accounts, txns = [], []
    ids = [a["id"] if isinstance(a, dict) and isinstance(a.get("id"), str) else None for a in rows]
    for a, ident in zip(rows, ids):
        try:
            if ident is not None and ids.count(ident) > 1:
                raise SourceError("SimpleFIN repeated an account ID. Check your connections.")
            account, found = _account(a if isinstance(a, dict) else {}, item_id)
        except SourceError as exc:
            problem = problem or exc
            a = a if isinstance(a, dict) else {}
            unread.append({"account_id": ident, "conn_id": a.get("conn_id"), "name": _text(a.get("name"))})
            continue
        accounts.append(account)
        txns += found
    if problem and not accounts:
        raise problem
    return {"accounts": accounts, "transactions": txns,
            "institution": " + ".join(names)[:120] or None, "unread": unread}


def _message(value) -> str:
    """A bank's message as one short line, without control characters or secrets."""
    shown = "".join(" " if unicodedata.category(c)[0] == "C" else c for c in str(value or ""))
    return " ".join(redact.text(shown).split())[:160]


def _range_notice(error) -> bool:
    """Whether an entry only says that a date range over 45 days is not recommended. Plainbook never asks for that
    many, so it says nothing about the data. One that says fewer days came than were asked for is an error."""
    e = error if isinstance(error, dict) else {"msg": error}
    code, msg = str(e.get("code") or "gen."), str(e.get("msg") or "").lower()
    if e.get("account_id") or e.get("conn_id") or not code.startswith("gen.") or code == "gen.auth":
        return False
    if not (re.search(r"(date|time|day)s?[ -]range|start-date|range of [0-9]+ days", msg)
            and re.search(r"exceed|recommend|capped|longer|more than|too (long|large|wide|big)", msg)):
        return False
    limit = min((int(n) for n in re.findall(r"([0-9]{1,4})[ -]day", msg)), default=None)
    if limit is not None and limit >= WINDOW_DAYS:
        return True
    return not re.search(r"(was|were|been) (capped|cut|limited|shortened|truncated)", msg) and (limit is None or "recommend" in msg)


def _only_bank(said: str, payload: dict):
    """The connection a plain sentence is about: the only one it names after "connection to". None when a name is part
    of another one, or two connections may be at the same bank."""
    rows = [c for c in payload.get("connections") or [] if isinstance(c, dict)]
    names = [(c.get("conn_id"), _text(c.get("name") or c.get("org_name"), 80) or "", _text(c.get("org_name"), 80) or "") for c in rows]
    found = [(conn, name.lower()) for conn, name, _ in names if name and re.search(rf"\b[Cc]onnection to {re.escape(name)}(\W|$)", said)]
    if len(found) == 1 and sum(found[0][1] in name.lower() or found[0][1] in org.lower() for _, name, org in names) == 1:
        return found[0][0]
    return None


def reported(payload: dict, accounts: list[dict], unread=()) -> tuple[str | None, bool, set]:
    """What SimpleFIN reported: a line to show, whether it can touch every account, and the accounts it names."""
    accounts = [*accounts, *unread]
    errors = payload.get("errlist") or []
    errors = list(errors) if isinstance(errors, list) else [errors]
    old = payload.get("errors") or []
    old = old if isinstance(old, list) else [old]
    if accounts:
        errors, old = ([e for e in found if not _range_notice(e)] for found in (errors, old))
    said = [e.get("msg") for e in errors if isinstance(e, dict)]
    # The old list repeats the new one, sometimes in other words. Only a sentence too many can be news.
    extra = [e for e in old if e not in said]
    if len(extra) > sum(msg not in old for msg in said):
        errors += extra
    names = {str(c.get("conn_id")): _text(c.get("name") or c.get("org_name"), 80)
             for c in payload.get("connections") or [] if isinstance(c, dict)}
    lines, general, named, login = [], False, set(), False
    for e in errors:
        e = e if isinstance(e, dict) else {"msg": e, "conn_id": _only_bank(str(e), payload)}
        name = None
        login = login or str(e.get("code") or "").endswith(".auth")
        if e.get("account_id"):
            named.add(str(e["account_id"]))
            name = next((a["name"] for a in accounts if a["account_id"] == e["account_id"]), None)
        elif e.get("conn_id"):
            named |= {a["account_id"] for a in accounts if a["conn_id"] in (e["conn_id"], None)}
            name = names.get(str(e["conn_id"]))
        else:
            general = True
        # gen.api messages are for developers, not for people.
        line = "" if e.get("code") == "gen.api" else _message(e.get("msg"))
        line = line or "the bank data could not be read"
        if name and name not in line:
            line = f"{_message(name)}: {line}"
        if line not in lines:
            lines.append(line)
    for a in unread:
        line = f"{_message(a['name']) or 'One account'}: incomplete data was left out"
        # The bank's own message says it better.
        if a["account_id"] not in named and line not in lines:
            lines.append(line)
    if not lines:
        return None, general, named
    note = _sentence(("SimpleFIN: " + "; ".join(lines))[:240])
    return note + (" Sign in to the bank on SimpleFIN's site, then sync again." if login
                   else " The next sync tries again."), general, named


def _sentence(text: str) -> str:
    return text if text.endswith((".", "!", "?")) else text + "."


def read_history(get, saved: dict, today: date, item_id: str) -> dict:
    """Reads the newest days first, then further back only for accounts that still miss some.

    `saved` maps each stored account to the first and last day it has listed without a gap, the day of its oldest
    hold, and whether any charge is stored. An account with an error stays as it is and is asked again next time.
    `get` is told whether this is the newest page and whether it is in the newest 44 days. It returns None once
    the requests for such days are used up.
    """
    floor, end = today - timedelta(days=HISTORY_DAYS), today + timedelta(days=1)
    recent = end - timedelta(days=WINDOW_DAYS)
    # For each account read before: the first day it has, the day to reach so that no gap is left, and the day to
    # reach for its oldest hold.
    ready = {}
    for aid, (first, last, hold, _) in saved.items():
        # A last day in the future comes from a clock that was wrong: read everything again.
        if first and last and first <= last <= today:
            join = last - timedelta(days=OVERLAP_DAYS)
            ready[aid] = first, join, min(join, max(hold or last, last - timedelta(days=HOLD_DAYS)))
    lo = min(want for _, _, want in ready.values()) if ready and len(ready) == len(saved) else floor
    hi, lo = end, max(lo, recent)
    got, note, asked = None, None, 0
    txns, reach, covered, stopped, named = {}, {}, [], set(), set()

    def missing(aid):
        """The day before which this account still misses some."""
        first, _, want = ready.get(aid, (None, None, None))
        return min(reach[aid], first) if first and reach[aid] <= want else reach[aid]
    while True:
        try:
            payload = get(lo, hi, got is None, hi > recent)
            if payload is None:
                break
            try:
                page = parse(payload, item_id)
            except SourceError as exc:
                raise SourceError((reported(payload, [])[0] or str(exc)) + (SAVED if got is None else "")) from None
            said, general, hit = reported(payload, page["accounts"], page["unread"])
            if got is None and said and not page["accounts"]:
                raise SourceError(said + SAVED)
        except (net.NetError, SourceError) as exc:
            if got is None:
                raise
            note = note or f"{exc} Newer days are saved."
            break
        asked += 1
        newest = got is None
        if newest:
            got, named = page, hit
            for t in page["transactions"]:
                # The first charge of an account whose bank had sent none: there may be older ones now.
                if t["account_id"] in ready and not saved[t["account_id"]][3]:
                    del ready[t["account_id"]]
        note = note or (said and said + " Everything else is saved.")
        current, listed = ({a["account_id"] for a in p["accounts"]} for p in (got, page))
        for t in page["transactions"]:
            seen = txns.get(t["transaction_id"])
            if t["account_id"] in current and (seen is None or seen["pending"] and not t["pending"]):
                txns[t["transaction_id"]] = t
        for aid in current - stopped:
            if general or aid in hit or aid not in listed:
                stopped.add(aid)
                continue
            covered.append((aid, lo.isoformat(), None if newest else hi.isoformat()))
            reach[aid] = min(reach.get(aid, lo), lo)
        more = {aid: missing(aid) for aid in reach if aid not in stopped and missing(aid) > floor}
        if not more or asked >= (LATER_REQUESTS if more.keys() <= ready.keys() else FIRST_REQUESTS):
            break
        hi = max(more.values())
        lo = max(hi - timedelta(days=WINDOW_DAYS), floor)
    for aid, (first, join, _) in ready.items():
        if reach.get(aid, end) <= join:
            reach[aid] = min(reach[aid], first)
    return {"accounts": got["accounts"], "institution": got["institution"], "transactions": list(txns.values()),
            "note": note, "named": named, "reach": reach, "last": _heard(got["accounts"], today), "covered": covered, "stopped": stopped}


def _heard(accounts: list[dict], today: date) -> date:
    """The last day the bank data is known to reach. A clock that is ahead says today too early, so believe the
    newest balance date, unless it is so old that the bank must have stopped sending one."""
    newest = max((d for d in (_saved_day(a["balance_date"]) for a in accounts) if d), default=today)
    return newest if today - timedelta(days=HOLD_DAYS) <= newest <= today else today


def _same_kind(hold: dict, t: dict) -> int | None:
    """None unless both are the same amount at the same shop on one account; 1 when the names match in full."""
    if (hold["account_id"], hold["amount_cents"]) != (t["account_id"], t["amount_cents"]):
        return None
    keys = [engine.merchant_key(row["name"], None) for row in (hold, t)]
    one, two = ({w for w in key.split() if w.isalpha()} - {"pending", "hold", "auth", "authorization"} for key in keys)
    if one and two and not one & two:
        return None
    return int(bool(one) and keys[0] == keys[1])


def _alike(hold: dict, t: dict) -> tuple[int, int] | None:
    """How well a posted charge fits a hold that is gone, by name and by day, or None when it can't be the same.
    The day is -1 when the charge names a day of purchase that is not the hold's."""
    name = _same_kind(hold, t)
    if name is None:
        return None
    start = date.fromisoformat(hold["date"])
    days = (date.fromisoformat(t["date"]) - start).days
    if not -3 <= days <= FOLLOW_DAYS:
        return None
    # Some banks repeat the posting day as the day of purchase; that says nothing.
    if t["bought"] not in ("", t["date"]) and abs((date.fromisoformat(t["bought"]) - start).days) > 1:
        return name, -1
    return name, (3 if t["bought"] == hold["date"] else 2 if 0 <= days <= 5 else 1 if days <= 14 else 0)


def _dropped(hold: dict, covered) -> bool:
    return any(hold["account_id"] == a and lo <= hold["date"] and (hi is None or hold["date"] < hi) for a, lo, hi in covered)


def followed(holds: list[dict], went: list[dict], txns: list[dict], known: dict, saved: dict, covered, today: date) -> dict:
    """The posted charge each hold became, when only one fits: what a person wrote on the hold belongs there.

    A charge that fits two holds, or a hold that fits two charges, is left alone unless one fits better by name
    and by day. These fit only when nothing else of that shop and amount is around: a charge that names another
    day of purchase (an order charged when it ships), one the bank listed beside the hold, and one that comes
    up to a week after the hold went. `went` has the holds that are gone since an earlier sync, `known` the stored charges.
    """
    ids, held = {t["transaction_id"] for t in txns}, {h["transaction_id"] for h in holds}
    every = {**known, **{t["transaction_id"]: t for t in txns}}

    def usual(h, t):
        return any(ident not in (h["transaction_id"], t["transaction_id"]) and _same_kind(h, row) is not None
                   for ident, row in every.items())
    fits = {}
    for h in (h for h in [*holds, *went] if h["transaction_id"] not in ids):
        late = h["transaction_id"] not in held
        first, last = saved.get(h["account_id"], (None, None))[:2]
        dropped = late or _dropped(h, covered)
        for t in txns:
            old = known.get(t["transaction_id"]) or {}
            stamp, only = old.get("updated_at"), late
            if t["pending"] or old.get("pending_transaction_id") or t["transaction_id"] in held:
                continue
            if late and (_saved_day(t["date"]) - _saved_day(h["went"])).days > LATE_DAYS:
                continue
            if stamp:
                if late or not dropped or stamp <= h["updated_at"]:
                    # It was there while the hold was: another purchase.
                    continue
                only = not (first is None or h["date"] < str(first)
                            or h["date"] <= str(last) <= t["date"] and str(last) < stamp[:10] <= str(today))
            rank = _alike(h, t)
            if rank and (dropped or rank[1] > 0) and (rank[1] >= 0 and not only or not usual(h, t)):
                fits[h["transaction_id"], t["transaction_id"]] = rank

    def best(pair):
        rank = fits[pair]
        return all(other != rank and other[0] <= rank[0] and other[1] <= rank[1]
                   for rival, other in fits.items() if rival != pair and (rival[0] == pair[0] or rival[1] == pair[1]))
    return {t: h for h, t in filter(best, fits)}


def gone_holds(holds: list[dict], txns: list[dict], known, covered, became: dict) -> list[str]:
    """Stored holds to drop: the bank no longer lists them, or the same amount has since posted."""
    ids = {t["transaction_id"] for t in txns}
    posted = [t for t in txns if not t["pending"] and t["transaction_id"] not in known and t["transaction_id"] not in became]
    gone = []
    for h in holds:
        ident, aid, day, amount = (h[k] for k in ("transaction_id", "account_id", "date", "amount_cents"))
        if ident in ids:
            continue
        if ident in became.values() or _dropped(h, covered):
            gone.append(ident)
            continue
        # An account with an error may leave a hold out by mistake, so look for the charge it became.
        match = next((t for t in posted if (t["account_id"], t["amount_cents"]) == (aid, amount)
                      and 0 <= (date.fromisoformat(t["date"]) - date.fromisoformat(day)).days <= 14), None)
        if match:
            posted.remove(match)
            gone.append(ident)
    return gone


def _saved_day(value) -> date | None:
    try:
        return date.fromisoformat(value or "")
    except ValueError:
        return None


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
            today = datetime.now(timezone.utc).date()
            # Another access URL can list the same accounts, so look at every SimpleFIN account we have.
            ours = f"item_id IN (SELECT item_id FROM items WHERE env='{ENV}')"
            cols = ("transaction_id", "account_id", "date", "amount_cents", "name", "updated_at")
            holds = [dict(zip(cols, h)) for h in st.db.execute(
                f"""SELECT transaction_id, account_id, max(date, coalesce(authorized_date, date)) AS date, amount_cents, name, updated_at
                    FROM transactions WHERE {ours} AND pending=1 ORDER BY 3 DESC, transaction_id""")
                if _saved_day(h[2])]
            went = [dict(zip((*cols[:-1], "went"), h)) for h in st.db.execute(
                f"SELECT {', '.join(cols[:-1])}, went FROM simplefin_holds ORDER BY date DESC, transaction_id")]
            oldest = {h["account_id"]: _saved_day(h["date"]) for h in holds}
            saved = {aid: (_saved_day(first), _saved_day(last), oldest.get(aid), bool(some)) for aid, first, last, some in st.db.execute(
                f"""SELECT account_id, listed_from, listed_to,
                           EXISTS(SELECT 1 FROM transactions t WHERE t.account_id=accounts.account_id) FROM accounts WHERE {ours}""")}

            def get(first, last, newest, recent):
                at = int(datetime.now(timezone.utc).timestamp())
                spent, clear = st.requests_today(at)
                if spent >= DAY_REQUESTS and newest:
                    st.count_request(at, sent=False)
                    raise net.LimitReached(clear)
                if spent >= DAY_REQUESTS - (0 if recent else KEPT_REQUESTS):
                    return None
                st.count_request(at)
                seconds = {k: int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())
                           for k, d in (("start-date", first), ("end-date", last))}
                try:
                    return net.simplefin_get(access, "/accounts", {**seconds, "pending": "1", "version": "2"})
                except net.NotSent:
                    st.forget_request()
                    raise

            try:
                got = read_history(get, saved, today, item_id)
            except net.NetError as exc:
                st.record_run(item_id, started, False, None, getattr(exc, "code", "NETWORK"))
                exc.args = (f"{exc}{SAVED}",)
                raise
            except SourceError:
                st.db.execute(
                    """INSERT INTO items(item_id, env, token_item, bank_last_failure) VALUES(?,?,?,?)
                       ON CONFLICT(item_id) DO UPDATE SET bank_last_failure=excluded.bank_last_failure""",
                    (item_id, ENV, self.cipher().encrypt(access), store.now()))
                st.record_run(item_id, started, False, None, "SIMPLEFIN_ERROR")
                raise
            cols = ("transaction_id", "account_id", "amount_cents", "name", "updated_at", "pending_transaction_id", "date")
            known = {row[0]: dict(zip(cols, row)) for row in st.db.execute(f"SELECT {', '.join(cols)} FROM transactions WHERE {ours}")}
            became = followed(holds, went, got["transactions"], known, saved, got["covered"], today)
            removed = gone_holds(holds, got["transactions"], known, got["covered"], became)
            for t in got["transactions"]:
                t["pending_transaction_id"] = became.get(t["transaction_id"]) or known.get(t["transaction_id"], {}).get("pending_transaction_id")
                t["date"] = stored_day(t, known.get(t["transaction_id"], {}).get("date"), date.today().isoformat())
            added = [t for t in got["transactions"] if t["transaction_id"] not in known]
            modified = [t for t in got["transactions"] if t["transaction_id"] in known]
            fetched, note = store.now(), got["note"]
            balance_days = dict(st.db.execute("SELECT account_id, date(max(fetched_at)) FROM balances GROUP BY account_id"))
            for a in got["accounts"]:
                # A bank that can't sign in may resend an old balance. Keep the newer one we have.
                if a["account_id"] in got["named"] and a["balance_date"] < (balance_days.get(a["account_id"]) or ""):
                    a["balances"] = {"current": None, "observed_at": None}
            cursor = st.cursor(item_id) if got["stopped"] else today.isoformat()
            with st.transaction():
                st.upsert_item(item_id, ENV, self.cipher().encrypt(access), None, got["institution"],
                               "SIMPLEFIN_BANK_ERROR" if note else None, fetched, fetched if note else None)
                st.upsert_accounts(item_id, got["accounts"], fetched)
                for a in got["accounts"]:
                    for table in ("accounts", "transactions"):
                        st.db.execute(f"UPDATE {table} SET item_id=? WHERE account_id=? AND item_id<>? AND {ours}",
                                      (item_id, a["account_id"], item_id))
                st.db.execute("DELETE FROM items WHERE env=? AND item_id<>? AND item_id NOT IN (SELECT item_id FROM accounts)",
                              (ENV, item_id))
                counts = st.apply_sync(item_id, added, modified, removed, cursor, replace=False)
                listed = {t["transaction_id"] for t in got["transactions"]}
                st.remember_holds([{**h, "went": today.isoformat()} for h in holds if h["transaction_id"] in removed],
                                  [*became.values(), *listed], (today - timedelta(days=FOLLOW_DAYS + 3)).isoformat())
                st.db.executemany("UPDATE accounts SET listed_from=?, listed_to=? WHERE account_id=?",
                                  [(day.isoformat(), got["last"].isoformat(), aid) for aid, day in got["reach"].items()])
                st.record_run(item_id, started, True, counts, None)
            return {**counts, "note": note} if note else counts
        finally:
            st.close()
