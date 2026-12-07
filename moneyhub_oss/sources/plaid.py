
import re

from . import net

MUTATION_DURING_PAGINATION = "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
SYNC_PAGE = 500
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
                     client_name: str = "moneyhub-oss") -> dict:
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
                              **self._auth)["accounts"]

    def sync_page(self, access_token: str, cursor: str | None) -> dict:
        body = {"access_token": access_token, "count": SYNC_PAGE}
        if cursor:
            body["cursor"] = cursor
        return net.plaid_post(self.env, "/transactions/sync", body, **self._auth)


def parse_item(resp: dict) -> dict:
    item = resp.get("item") or {}
    err = item.get("error") or {}
    tstatus = ((resp.get("status") or {}).get("transactions") or {})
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
    pfc = t.get("personal_finance_category") or {}
    party = _merchant_party(t)
    amount = t.get("amount")
    return {
        "transaction_id": t["transaction_id"],
        "account_id": t["account_id"],
        "item_id": item_id,
        "date": t["date"],
        "authorized_date": t.get("authorized_date"),
        "amount_cents": int(round(float(amount) * 100)),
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
    restarts = 0
    while True:
        added, modified, removed, cur = [], [], [], cursor
        try:
            while True:
                page = client.sync_page(access_token, cur)
                added += [parse_txn(t, item_id) for t in page.get("added", [])]
                modified += [parse_txn(t, item_id) for t in page.get("modified", [])]
                removed += [r["transaction_id"] for r in page.get("removed", [])]
                cur = page.get("next_cursor") or cur
                if not page.get("has_more"):
                    break
        except net.PlaidError as exc:
            if exc.code == MUTATION_DURING_PAGINATION and restarts < max_restarts:
                restarts += 1
                continue
            raise
        return {"added": added, "modified": modified, "removed": removed, "cursor": cur,
                "restarts": restarts, "status": page.get("transactions_update_status")}
