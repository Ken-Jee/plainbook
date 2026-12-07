from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from typing import Protocol
from urllib.parse import urlsplit

from . import hubdb, webpush
from .secretstore import default_store

WEBHOOK_TIMEOUT_S = 10.0


class NotifierError(Exception):
    pass


class Notifier(Protocol):
    name: str

    def send(self, title: str, body: str, url: str | None = None, **opts) -> bool: ...


class NullNotifier:
    name = "none"

    def send(self, title: str, body: str, url: str | None = None, **opts) -> bool:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _http_post(url: str, data: bytes, headers: dict, timeout: float) -> int:
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        code = e.code
        e.close()
        return code


class WebhookNotifier:
    name = "webhook"

    def __init__(self, url: str, post=None, timeout: float = WEBHOOK_TIMEOUT_S):
        parts = urlsplit(url or "")
        if parts.scheme != "https" or not parts.hostname:
            raise NotifierError("the webhook URL must be an https URL")
        self.url = url
        self.timeout = timeout
        self._post = post or _http_post
        self.retry = False
        self.dropped = 0

    def send(self, title: str, body: str, url: str | None = None, **opts) -> bool:
        data = json.dumps({"title": title, "body": body, "url": url}).encode()
        try:
            status = self._post(self.url, data, {"Content-Type": "application/json"}, self.timeout)
        except (OSError, http.client.HTTPException):
            self.retry = True
            return False
        self.retry = status == 429 or status >= 500
        return 200 <= status < 300


class WebPushNotifier:
    name = "webpush"

    def __init__(self, conn, key: str | None, subject: str | None = None, transport=None):
        self.conn = conn
        self.key = key
        self.subject = subject or webpush.DEFAULT_SUB
        self.transport = transport
        self.retry = False
        self.dropped = 0
        self.pub: str | None = None

    def prepare(self, data_dir, out: dict) -> str | None:
        from . import notify
        ok, why = webpush.available()
        if not ok:
            return f"unavailable: {why}"
        if not self.key:
            return "no key: MONEYHUB_VAPID_KEY (or MONEYHUB_VAPID_KEY_FILE) was not handed to the sender"
        try:
            self.pub = webpush.public_from_private(self.key)
        except webpush.PushUnavailable as e:
            return f"bad key: {e}"
        stored = notify.public_key(data_dir)
        if stored != self.pub:
            notify.write_public_key(data_dir, self.pub)
            if stored:
                out["status"] = "key changed: devices must turn notifications on again"
        out["dropped"] += self.conn.execute("DELETE FROM push_subscriptions WHERE vapid_pub != ?", (self.pub,)).rowcount
        return None

    def has_devices(self) -> bool:
        return bool(self.conn.execute("SELECT 1 FROM push_subscriptions LIMIT 1").fetchone())

    def send(self, title: str, body: str, url: str | None = None, *, tag: str | None = None, ts: str | None = None,
             topic: str | None = None, ttl: int = webpush.TTL_S, now=None, **opts) -> bool:
        from . import notify
        conn = self.conn
        self.retry = False
        self.dropped = 0
        payload = {"title": title, "body": body, "url": url, "tag": tag, "ts": ts}
        delivered = False
        for s in hubdb.rows(conn, "SELECT * FROM push_subscriptions ORDER BY id"):
            try:
                st = webpush.send(s, payload, self.key, subject=self.subject, ttl=ttl, topic=topic, transport=self.transport)
            except webpush.EndpointRefused:
                conn.execute("DELETE FROM push_subscriptions WHERE id=?", (s["id"],))
                self.dropped += 1
                continue
            except (OSError, http.client.HTTPException):
                conn.execute("UPDATE push_subscriptions SET last_status=? WHERE id=?", (0, s["id"]))
                self.retry = True
                continue
            except ValueError:
                conn.execute("UPDATE push_subscriptions SET failures=failures+1, last_status=? WHERE id=?", (0, s["id"]))
                continue
            if st in (200, 201, 202):
                delivered = True
                conn.execute("UPDATE push_subscriptions SET last_ok_at=?, last_status=?, failures=0 WHERE id=?",
                             (notify._utc(now) if now else None, st, s["id"]))
            elif st in (404, 410):
                conn.execute("DELETE FROM push_subscriptions WHERE id=?", (s["id"],))
                self.dropped += 1
            elif st == 429 or st >= 500:
                self.retry = True
                conn.execute("UPDATE push_subscriptions SET last_status=? WHERE id=?", (st, s["id"]))
            else:
                conn.execute("UPDATE push_subscriptions SET failures=failures+1, last_status=? WHERE id=?", (st, s["id"]))
        self.dropped += conn.execute("DELETE FROM push_subscriptions WHERE failures >= ?", (notify.DROP_AFTER,)).rowcount
        return delivered


def from_config(cfg, *, conn=None, key: str | None = None, transport=None, subject: str | None = None, secrets=None,
                post=None) -> Notifier:
    kind = (getattr(cfg, "notifier", None) or "none").strip().lower()
    store = secrets or default_store()
    if kind == "none":
        return NullNotifier()
    if kind == "webpush":
        if conn is None:
            raise NotifierError("the webpush notifier needs the app store")
        return WebPushNotifier(conn, key if key is not None else store.get("MONEYHUB_VAPID_KEY"),
                               subject or store.get("MONEYHUB_PUSH_SUB"), transport)
    if kind == "webhook":
        url = store.get("MONEYHUB_NOTIFY_WEBHOOK_URL")
        if not url:
            raise NotifierError("MONEYHUB_NOTIFY_WEBHOOK_URL is not set")
        return WebhookNotifier(url, post=post)
    raise NotifierError(f"unknown notifier {kind!r}; choose none, webpush or webhook")
