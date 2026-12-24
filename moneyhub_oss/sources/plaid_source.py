
import sqlite3
from pathlib import Path

from .. import secretstore
from . import crypto, net, plaid, plaidconfig, store
from . import SourceNotConfigured


class SourceError(Exception):
    pass


class PlaidSource:
    name = "plaid"

    def __init__(self, client=None, cipher=None, secrets=None, store_cls=None):
        self._client, self._cipher, self._secrets = client, cipher, secrets
        self._store_cls = store_cls or store.Store

    def client(self, cfg=None):
        if self._client is None and cfg is not None:
            from .setup import saved
            got = saved(cfg.bank_db, "plaid", self.cipher)
            if got:
                self._client = plaid.Plaid(got["env"], got["client_id"], got["secret"])
                self.redirect_uri = got.get("redirect_uri") or ""
        if self._client is None:
            try:
                cfg = plaidconfig.from_env()
            except plaidconfig.ConfigError as e:
                raise SourceNotConfigured(f"plaid: {e}; set PLAID_ENV and PLAID_CLIENT_ID in the sync process") from None
            secret = (self._secrets or secretstore.default_store()).get("PLAID_SECRET")
            if not secret:
                raise SourceNotConfigured("plaid: set PLAID_SECRET (or PLAID_SECRET_FILE) in the sync process")
            self._client = plaid.Plaid(cfg.env, cfg.client_id, secret)
        return self._client

    def cipher(self):
        if self._cipher is None:
            self._cipher = crypto.from_secrets(store=self._secrets)
        return self._cipher

    def open_store(self, cfg):
        path = Path(cfg.bank_db)
        return self._store_cls(path.parent, name=path.name)

    def sync(self, cfg) -> dict:
        client, cipher = self.client(cfg), self.cipher()
        st = self.open_store(cfg)
        total = {"added": 0, "modified": 0, "removed": 0}
        try:
            items = st.db.execute("SELECT item_id, env, token_item FROM items WHERE env=? ORDER BY item_id",
                                  (client.env,)).fetchall()
            failed = []
            for item_id, env, blob in items:
                started = store.now()
                try:
                    self._one(client, st, item_id, env, blob, cipher.decrypt(blob), started, total)
                except crypto.TokenError:
                    st.record_run(item_id, started, False, None, "TOKEN_UNREADABLE")
                    failed.append("TOKEN_UNREADABLE")
                except net.PlaidError as exc:
                    st.save_failure(exc.path, exc.status, exc.info)
                    st.record_run(item_id, started, False, None, exc.code or "PLAID_ERROR")
                    failed.append(exc.code or "PLAID_ERROR")
                except net.Incomplete:
                    st.record_run(item_id, started, False, None, "INCOMPLETE_RESPONSE")
                    failed.append("INCOMPLETE_RESPONSE")
                except net.NetError:
                    st.record_run(item_id, started, False, None, "NETWORK")
                    failed.append("NETWORK")
                except sqlite3.Error:
                    st.record_run(item_id, started, False, None, "SAVE_FAILED")
                    failed.append("SAVE_FAILED")
            if items and len(failed) == len(items):
                raise SourceError(f"plaid: every bank connection failed ({failed[0]}); nothing was updated")
            return total
        finally:
            st.close()

    def _one(self, client, st, item_id, env, blob, token, started, total) -> None:
        info = plaid.parse_item(client.item(token), item_id)
        accounts = plaid.checked_accounts(client.accounts(token))
        cur = st.cursor(item_id)
        changes = plaid.fetch_changes(client, token, cur, item_id)
        with st.transaction():
            st.upsert_item(item_id, env, blob, info.get("institution_id"), info.get("institution_name"),
                           info.get("item_error"), info.get("bank_success"), info.get("bank_failure"))
            st.upsert_accounts(item_id, accounts, store.now())
            counts = st.apply_sync(item_id, changes["added"], changes["modified"], changes["removed"],
                                   changes["cursor"], replace=cur is None)
        for k in total:
            total[k] += counts[k]
        st.record_run(item_id, started, True, counts, None)
