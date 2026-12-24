
import re
import time
from datetime import date

from . import net, store

MUTATION_DURING_PAGINATION = "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
SYNC_PAGE = 500
MAX_SYNC_PAGES = 1000
MAX_SYNC_SECONDS = 300
DAYS_REQUESTED = 730


class Plaid:
    def __init__(self, env: str, client_id: str, secret: str):
        self.env = env
        self._auth = {"client_id": client_id, "secret": secret}

    def sandbox_public_token(self, institution_id: str) -> str:
        body = {"institution_id": institution_id, "initial_products": ["transactions"],
                "options": {"transactions": {"days_requested": DAYS_REQUESTED}}}
        return net.plaid_post(self.env, "/sandbox/public_token/create", body, **self._auth)["public_token"]

    def link_token(self, client_user_id: str) -> str:
        return self.link_session(client_user_id)["link_token"]

    def link_session(self, client_user_id: str, access_token: str | None = None,
                     account_selection: bool = False, redirect_uri: str | None = None,
                     client_name: str = "Plainbook") -> dict:
        body = {"client_name": client_name, "language": "en", "country_codes": ["US"],
                "user": {"client_user_id": client_user_id}}
        if redirect_uri:
            body["redirect_uri"] = redirect_uri
        if access_token:
            body["access_token"] = access_token
            if account_selection:
                body["update"] = {"account_selection_enabled": True}
        else:
            body.update(products=["transactions"], transactions={"days_requested": DAYS_REQUESTED})
        r = net.plaid_post(self.env, "/link/token/create", body, **self._auth)
        return {"link_token": r["link_token"], "expiration": r.get("expiration")}

    def exchange(self, public_token: str) -> tuple[str, str]:
        r = net.plaid_post(self.env, "/item/public_token/exchange",
                           {"public_token": public_token}, **self._auth)
        return r["access_token"], r["item_id"]

    def item(self, access_token: str) -> dict:
        return net.plaid_post(self.env, "/item/get", {"access_token": access_token}, **self._auth)

    def accounts(self, access_token: str) -> list[dict]:
        return net.plaid_post(self.env, "/accounts/get", {"access_token": access_token},
                              **self._auth).get("accounts")

    def sync_page(self, access_token: str, cursor: str | None) -> dict:
        body = {"access_token": access_token, "count": SYNC_PAGE}
        if cursor:
            body["cursor"] = cursor
        return net.plaid_post(self.env, "/transactions/sync", body, **self._auth)


def _required(row, key):
    value = row.get(key) if isinstance(row, dict) else None
    if not isinstance(value, str) or not value.strip():
        raise net.Incomplete()
    return value


def _amount(value):
    try:
        cents = store.cents(value)
    except (TypeError, ValueError, OverflowError):
        cents = None
    if isinstance(value, bool) or cents is None or not -(2**63) < cents < 2**63:
        raise net.Incomplete()
    return cents


def checked_accounts(accounts):
    if not isinstance(accounts, list):
        raise net.Incomplete()
    for account in accounts:
        _required(account, "account_id")
        balances = account.get("balances")
        if not isinstance(balances, dict) or "current" not in balances:
            raise net.Incomplete()
        for key in ("current", "available", "limit"):
            if balances.get(key) is not None:
                _amount(balances[key])
    return accounts


def parse_item(resp: dict, expected_id: str) -> dict:
    item = resp.get("item") or {}
    if _required(item, "item_id") != expected_id:
        raise net.Incomplete()
    err = item.get("error") or {}
    status = resp.get("status") or {}
    if not isinstance(status, dict) or not isinstance(status.get("transactions") or {}, dict):
        raise net.Incomplete()
    tstatus = status.get("transactions") or {}
    return {
        "item_id": item.get("item_id"),
        "institution_id": item.get("institution_id"),
        "institution_name": item.get("institution_name"),
        "item_error": err.get("error_code") if isinstance(err, dict) else None,
        "bank_success": tstatus.get("last_successful_update"),
        "bank_failure": tstatus.get("last_failed_update"),
    }


def _https_url(v) -> str | None:
    if not isinstance(v, str) or len(v) > 512 or not v.startswith("https://") or any(c.isspace() for c in v):
        return None
    return v


def _domain(v) -> str | None:
    if not isinstance(v, str):
        return None
    host = v.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0].removeprefix("www.")
    return host if len(host) <= 253 and re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host) else None


def _merchant_party(t: dict) -> dict:
    return next((c for c in t.get("counterparties") or [] if isinstance(c, dict) and c.get("type") == "merchant"), {})


def parse_txn(t: dict, item_id: str) -> dict:
    _required(t, "transaction_id")
    _required(t, "account_id")
    try:
        day = _required(t, "date")
        if date.fromisoformat(day).isoformat() != day:
            raise net.Incomplete()
    except ValueError:
        raise net.Incomplete() from None
    pfc = t.get("personal_finance_category") or {}
    if not isinstance(pfc, dict) or not isinstance(t.get("counterparties") or [], list):
        raise net.Incomplete()
    party = _merchant_party(t)
    amount = t.get("amount")
    return {
        "transaction_id": t["transaction_id"],
        "account_id": t["account_id"],
        "item_id": item_id,
        "date": t["date"],
        "authorized_date": t.get("authorized_date"),
        "amount_cents": _amount(amount),
        "currency": t.get("iso_currency_code") or t.get("unofficial_currency_code"),
        "name": t.get("name"),
        "merchant_name": t.get("merchant_name"),
        "pending": int(bool(t.get("pending"))),
        "pending_transaction_id": t.get("pending_transaction_id"),
        "category_primary": pfc.get("primary"),
        "category_detailed": pfc.get("detailed"),
        "payment_channel": t.get("payment_channel"),
        "logo_url": _https_url(t.get("logo_url")) or _https_url(party.get("logo_url")),
        "website": _domain(t.get("website")) or _domain(party.get("website")),
    }


def fetch_changes(client: Plaid, access_token: str, cursor: str | None, item_id: str,
                  max_restarts: int = 3) -> dict:
    restarts = pages = 0
    deadline = time.monotonic() + MAX_SYNC_SECONDS
    while True:
        added, modified, removed, cur = {}, {}, {}, cursor
        seen = {cursor}
        try:
            while True:
                if pages >= MAX_SYNC_PAGES or time.monotonic() >= deadline:
                    raise net.Incomplete()
                pages += 1
                page = client.sync_page(access_token, cur)
                if time.monotonic() >= deadline or not isinstance(page.get("has_more"), bool):
                    raise net.Incomplete()
                if any(not isinstance(page.get(k), list) for k in ("added", "modified", "removed")):
                    raise net.Incomplete()
                quiet = not (page["has_more"] or page["added"] or page["modified"] or page["removed"])
                if quiet and not cur and page.get("next_cursor") == "":
                    # A new bank whose history is not ready yet. The next sync asks again.
                    break
                nxt = _required(page, "next_cursor")
                if nxt in seen and (nxt != cur or not quiet):
                    raise net.Incomplete()
                seen.add(nxt)
                # The latest word on a charge wins, also when it goes and comes back.
                for new, out in ((page["added"], added), (page["modified"], modified)):
                    for t in new:
                        row = parse_txn(t, item_id)
                        for older in (added, modified, removed):
                            older.pop(t["transaction_id"], None)
                        out[t["transaction_id"]] = row
                removed.update((_required(r, "transaction_id"), None) for r in page["removed"])
                cur = nxt
                if not page["has_more"]:
                    break
        except net.PlaidError as exc:
            if exc.code == MUTATION_DURING_PAGINATION and restarts < max_restarts:
                restarts += 1
                continue
            raise
        return {"added": list(added.values()), "modified": list(modified.values()), "removed": list(removed), "cursor": cur,
                "restarts": restarts, "status": page.get("transactions_update_status")}
