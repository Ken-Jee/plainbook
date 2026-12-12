
import os
import time
from datetime import datetime, timedelta, timezone

from .. import connections as conns, heavylock
from . import SourceNotConfigured, crypto, linkpage, net, plaid, plaid_source

REQUEST = "request.json"
RESULT = "result.json"
EXIT = "exit.json"
STATE = "state.json"
WAIT_SECONDS = 600
POLL_SECONDS = 0.25


class LinkJobError(Exception):
    pass


def now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def client_user_id(cfg) -> str:
    return conns.opaque("u", str(cfg.data_dir))


class LinkWorker:

    def __init__(self, cfg, client=None, cipher=None, secrets=None, store_cls=None, wait_seconds=WAIT_SECONDS,
                 page_mode=False, page_bind=None, page_port=0, on_ready=None):
        self.cfg = cfg
        self.wait_seconds = wait_seconds
        self.dir = conns.link_dir(cfg.data_dir)
        self.page_mode, self.page_bind, self.page_port, self.on_ready = page_mode, page_bind, page_port, on_ready
        self._source = plaid_source.PlaidSource(client=client, cipher=cipher, secrets=secrets, store_cls=store_cls)

    def _write(self, name: str, payload: dict) -> None:
        conns.write_json(self.dir / name, payload)

    def _state(self, rid: str, state: str, **extra) -> dict:
        payload = {"id": rid, "state": state, "updated_at": now(), **extra}
        self._write(STATE, payload)
        return payload

    def _drop(self, name: str) -> None:
        try:
            (self.dir / name).unlink()
        except FileNotFoundError:
            pass

    def _claim(self) -> dict | None:
        target = self.dir / f"request.{os.getpid()}.json"
        try:
            os.rename(self.dir / REQUEST, target)
        except FileNotFoundError:
            return None
        try:
            return conns.read_json(target)
        finally:
            self._drop(target.name)

    def once(self, poll: float = POLL_SECONDS) -> str | None:
        req = self._claim()
        if not req:
            return None
        rid = req.get("id")
        if req.get("mode") not in conns.MODES or not isinstance(rid, str):
            self._state(str(rid), "failed", error="the connection request is malformed")
            return "failed"
        try:
            return self._run(req, poll)
        except (SourceNotConfigured, crypto.TokenError) as e:
            self._state(rid, "failed", error=str(e)[:200])
            self._drop(RESULT)
            return "failed"
        except (net.NetError, LinkJobError) as e:
            self._state(rid, "failed", error=str(e)[:200])
            self._drop(RESULT)
            return "failed"
        except OSError as e:
            self._state(rid, "failed", error=f"the sync process cannot reach the bank store ({type(e).__name__})")
            self._drop(RESULT)
            return "failed"
        except Exception as e:
            self._state(rid, "failed", error=type(e).__name__)
            self._drop(RESULT)
            return "failed"

    def _run(self, req: dict, poll: float) -> str:
        rid, mode = req["id"], req["mode"]
        client, cipher = self._source.client(self.cfg), self._source.cipher()
        store = self._source.open_store(self.cfg)
        try:
            self._state(rid, "preparing", message="Preparing Plaid")
            token = None
            if mode != "add_bank":
                item_id = req.get("item_id")
                if not isinstance(item_id, str):
                    raise LinkJobError("the request names no bank connection")
                row = store.db.execute("SELECT token_item FROM items WHERE item_id=?", (item_id,)).fetchone()
                if not row:
                    raise LinkJobError("that bank connection is not in the bank store")
                token = cipher.decrypt(row[0])
            session = client.link_session(client_user_id(self.cfg), token, account_selection=mode == "add_accounts",
                                          redirect_uri=self._redirect())
            expires = session.get("expiration") or (datetime.now(timezone.utc) + timedelta(minutes=30)
                                                    ).replace(microsecond=0).isoformat()
            self._state(rid, "ready", link_token=session["link_token"], expires_at=expires,
                        message="Open Plaid to choose accounts" if mode != "add_bank" else "Open Plaid to pick your bank")
            if self.page_mode:
                got = linkpage.serve_once(session["link_token"], self.page_bind, self.page_port, on_ready=self.on_ready)
                res = {"id": rid, "public_token": got["public_token"], "institution_id": got.get("institution")}
                return self._finish(rid, mode, res, client, cipher, store, req)
            end = time.monotonic() + self.wait_seconds
            while time.monotonic() < end:
                ex = conns.read_json(self.dir / EXIT)
                if ex and ex.get("id") == rid:
                    self._drop(EXIT)
                    code = ex.get("error_code")
                    return self._state(rid, "failed" if code else "cancelled", error=code)["state"]
                res = conns.read_json(self.dir / RESULT)
                if res and res.get("id") == rid:
                    self._drop(RESULT)
                    return self._finish(rid, mode, res, client, cipher, store, req)
                time.sleep(poll)
            return self._state(rid, "expired", error="the Plaid window closed; start again")["state"]
        finally:
            store.close()

    def _redirect(self) -> str | None:
        from . import plaidconfig
        if getattr(self._source, "redirect_uri", None):
            return self._source.redirect_uri
        try:
            return plaidconfig.from_env().redirect_uri or None
        except plaidconfig.ConfigError:
            return None

    def _finish(self, rid: str, mode: str, res: dict, client, cipher, store, req: dict) -> str:
        token = res.get("public_token")
        if not isinstance(token, str) or not conns.PUBLIC_TOKEN_RE.fullmatch(token):
            raise LinkJobError("Plaid returned an unexpected public token")
        self._state(rid, "exchanging", message="Saving the connection")
        before = store.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        access, item_id = client.exchange(token)
        if mode != "add_bank" and item_id != req.get("item_id"):
            raise LinkJobError("Plaid returned a different bank connection than the one you chose")
        with heavylock.hold(self.cfg.data_dir):
            if mode == "add_bank":
                store.upsert_item(item_id, client.env, cipher.encrypt(access),
                                  res.get("institution_id"), res.get("institution_name"), None, None, None)
            else:
                store.db.execute("UPDATE items SET token_item=? WHERE item_id=?",
                                 (cipher.encrypt(access), item_id))
        info: dict = {}
        try:
            info = plaid.parse_item(client.item(access), item_id)
            accounts = plaid.checked_accounts(client.accounts(access))
            self._state(rid, "syncing", message="Pulling your accounts")
            cur = store.cursor(item_id)
            changes = plaid.fetch_changes(client, access, cur, item_id)
        except Exception as e:
            with heavylock.hold(self.cfg.data_dir):
                if mode == "add_bank":
                    store.upsert_item(item_id, client.env, cipher.encrypt(access),
                                      info.get("institution_id") or res.get("institution_id"),
                                      info.get("institution_name") or res.get("institution_name"),
                                      info.get("item_error"), info.get("bank_success"), info.get("bank_failure"))
                else:
                    store.db.execute("UPDATE items SET token_item=? WHERE item_id=?",
                                     (cipher.encrypt(access), item_id))
                store.record_run(item_id, now(), False, None, type(e).__name__)
            raise
        with heavylock.hold(self.cfg.data_dir):
            store.upsert_item(item_id, client.env, cipher.encrypt(access),
                              info.get("institution_id") or res.get("institution_id"),
                              info.get("institution_name") or res.get("institution_name"), info.get("item_error"),
                              info.get("bank_success"), info.get("bank_failure"))
            store.upsert_accounts(item_id, accounts, now())
            counts = store.apply_sync(item_id, changes["added"], changes["modified"], changes["removed"],
                                      changes["cursor"], replace=cur is None)
            store.record_run(item_id, now(), True, counts, None)
        after = store.db.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
        result = {"item": conns.opaque("c", item_id), "accounts_before": before, "accounts_after": after,
                  "new_accounts": after - before, "transactions_added": counts["added"]}
        return self._state(rid, "done", message="Connected", result=result)["state"]

    def run(self, poll: float = POLL_SECONDS, stop=None) -> None:
        while not (stop and stop.is_set()):
            if self.once(poll=poll) is None:
                time.sleep(poll * 2)
