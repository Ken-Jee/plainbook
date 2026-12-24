
import base64
import http.client
import json
import os
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request

from . import redact

PLAID_HOSTS = {"sandbox": "sandbox.plaid.com", "production": "production.plaid.com"}
PLAID_PATHS = frozenset({
    "/link/token/create",
    "/item/public_token/exchange",
    "/transactions/sync",
    "/accounts/get",
    "/item/get",
})
SANDBOX_PATHS = frozenset({"/sandbox/public_token/create"})
SIMPLEFIN_PATHS = frozenset({"/accounts"})
SIMPLEFIN_LOOPBACK = ("127.0.0.1", "::1", "localhost")
LOOPBACK_TEST_FLAG = "MONEYHUB_TEST_LOOPBACK_BANKS"


def loopback_stand_ins() -> bool:
    """Whether bank requests may go to a plain-http loopback stand-in. Only the test suites set this
    (see platform::net::LOOPBACK_TEST_FLAG); a real install refuses plain http for bank traffic."""
    return os.environ.get(LOOPBACK_TEST_FLAG) == "1"
ONLY_PRODUCTS = ["transactions"]
PRODUCT_FIELDS = {"/link/token/create": "products", "/sandbox/public_token/create": "initial_products"}
EXTRA_PRODUCT_FIELDS = ("required_if_supported_products", "optional_products",
                        "additional_consented_products")
UPDATE_MODE_FIELDS = frozenset({"client_name", "language", "country_codes", "user", "access_token", "update", "redirect_uri"})
PLAID_VERSION = "2020-09-14"

TEST_URL_ENV = "MONEYHUB_TEST_PLAID_URL"
TIMEOUT = 30


class NetError(Exception):
    pass


class Incomplete(NetError):
    def __init__(self):
        super().__init__("The bank sent an incomplete response. Try syncing again.")


class Refused(NetError):
    pass


class NotSent(NetError):
    """The request never reached the other side: no name, no connection or no secure one."""


class SimpleFinError(NetError):
    """SimpleFIN answered with a status that isn't 200."""

    def __init__(self, status: int):
        self.code = f"SIMPLEFIN_{status}" if status in (401, 402, 403, 429) else "NETWORK"
        super().__init__(
            "SimpleFIN needs a payment before it sends more bank data. Check your SimpleFIN account." if status == 402
            else "SimpleFIN refused the saved connection. Connect SimpleFIN again." if status in (401, 403)
            else "SimpleFIN was asked too often today. Try again tomorrow." if status == 429
            else "SimpleFIN isn't working right now. Try again later." if status >= 500
            else f"SimpleFIN did not accept the request ({status}). Try again later.")


class CutOff(NetError):
    """The connection stopped in the middle of the answer."""


class BridgeError(NetError):
    """SimpleFIN could not be reached or read, in words for people."""


class BridgeNotSent(BridgeError, NotSent):
    pass


UNREADABLE = "SimpleFIN sent an answer that can't be read. Try again later."


def _bridge(method: str, url: str, headers: dict) -> tuple[int, bytes]:
    try:
        status, raw = _send(method, url, b"" if method == "POST" else None, headers)
        if 300 <= status < 400:
            raise Refused("redirect refused")
        return status, raw
    except Refused:
        raise BridgeError("SimpleFIN pointed to another address, so Plainbook stopped. "
                          "Try again later, or connect SimpleFIN again.") from None
    except CutOff:
        raise BridgeError(UNREADABLE) from None
    except NetError as exc:
        raise (BridgeNotSent if isinstance(exc, NotSent) else BridgeError)(
            "SimpleFIN did not answer. Check the internet connection, or wait for the next sync.") from None


class LimitReached(NetError):
    code = "SIMPLEFIN_LIMIT"

    def __init__(self, clear=True):
        super().__init__(
            "SimpleFIN allows 24 requests a day, and Plainbook sent them in the last 24 hours. It tries again later." if clear else
            "This computer's clock jumped, so Plainbook can't tell how many of SimpleFIN's 24 requests a day are left. "
            "Check the clock. Plainbook tries again within a day.")


class PlaidError(NetError):
    def __init__(self, status: int, info: dict, path: str = ""):
        self.status = status
        self.info = info
        self.path = path
        self.code = info.get("error_code") or ""
        super().__init__(redact.text(
            f"Plaid {path} {status} {info.get('error_type', '')}/{self.code}: "
            f"{info.get('error_message', '')} (request {info.get('request_id', '?')})"))



def plaid_base(env: str) -> str:
    if env not in PLAID_HOSTS:
        raise Refused(f"unknown Plaid env {env!r}")
    test = os.environ.get(TEST_URL_ENV)
    if test:
        if not loopback_stand_ins():
            raise Refused(f"{TEST_URL_ENV} is a test setting; it is refused unless {LOOPBACK_TEST_FLAG}=1")
        if env != "sandbox":
            raise Refused(f"{TEST_URL_ENV} is only honoured in sandbox")
        parts = urllib.parse.urlsplit(test)
        if (parts.scheme != "http" or parts.hostname != "127.0.0.1" or not parts.port
                or parts.username or parts.password or parts.path not in ("", "/")
                or parts.query or parts.fragment):
            raise Refused(f"{TEST_URL_ENV} must be http://127.0.0.1:PORT")
        return f"http://127.0.0.1:{parts.port}"
    return "https://" + PLAID_HOSTS[env]


def check_plaid_request(env: str, path: str, body: dict) -> str:
    if not isinstance(path, str) or not re.fullmatch(r"(/[a-z_]+)+", path):
        raise Refused(f"malformed Plaid path {path!r}")
    if path in PLAID_PATHS:
        pass
    elif path in SANDBOX_PATHS and env == "sandbox":
        pass
    else:
        raise Refused(f"Plaid path not allowed in {env}: {path}")
    if not isinstance(body, dict):
        raise Refused("Plaid body must be a JSON object")
    for field in EXTRA_PRODUCT_FIELDS:
        if field in body:
            raise Refused(f"{field} is not allowed")
    field = PRODUCT_FIELDS.get(path)
    if "redirect_uri" in body and not (isinstance(body["redirect_uri"], str)
                                       and re.fullmatch(r"https://[a-z0-9.-]+(:[0-9]{2,5})?/[A-Za-z0-9/_.-]*", body["redirect_uri"])):
        raise Refused("redirect_uri must be an https URL")
    if path == "/link/token/create" and "access_token" in body:
        check_update_mode(body)
    elif field and body.get(field) != ONLY_PRODUCTS:
        raise Refused(f"{path} may request {ONLY_PRODUCTS} only")
    url = plaid_base(env) + path
    host = urllib.parse.urlsplit(url).hostname
    if host not in (PLAID_HOSTS[env], "127.0.0.1"):
        raise Refused(f"host {host} is not pinned for {env}")
    return url


def check_update_mode(body: dict) -> None:
    extra = set(body) - UPDATE_MODE_FIELDS
    if extra:
        raise Refused(f"update-mode Link token may not carry {sorted(extra)}")
    if not isinstance(body.get("access_token"), str) or not body["access_token"]:
        raise Refused("update-mode Link token needs the Item's access token")
    upd = body.get("update")
    if upd is not None and (not isinstance(upd, dict) or set(upd) != {"account_selection_enabled"}
                            or not isinstance(upd["account_selection_enabled"], bool)):
        raise Refused("update may only set account_selection_enabled")


def plaid_post(env: str, path: str, body: dict, *, client_id: str, secret: str) -> dict:
    url = check_plaid_request(env, path, body)
    headers = {
        "Content-Type": "application/json",
        "Plaid-Version": PLAID_VERSION,
        "PLAID-CLIENT-ID": client_id,
        "PLAID-SECRET": secret,
    }
    status, raw = _send("POST", url, json.dumps(body).encode(), headers)
    try:
        payload = json.loads(raw)
    except ValueError:
        if status == 200:
            raise NetError(f"Plaid {path}: response is not JSON") from None
        payload = {}
    payload = redact.answer(payload, (client_id, secret))
    if status != 200:
        info = {k: payload.get(k) for k in
                ("error_type", "error_code", "error_message", "display_message", "request_id")
                if isinstance(payload, dict) and payload.get(k) is not None}
        raise PlaidError(status, info, path)
    if not isinstance(payload, dict):
        raise NetError(f"Plaid {path}: response is not a JSON object")
    return payload



def simplefin_parts(access_url: str) -> tuple[str, str]:
    if not isinstance(access_url, str) or not 1 <= len(access_url) <= 2048:
        raise Refused("the SimpleFIN access URL is malformed")
    parts = urllib.parse.urlsplit(access_url)
    host = parts.hostname or ""
    if parts.scheme not in ("https", "http") or parts.query or parts.fragment or not parts.path:
        raise Refused("the SimpleFIN access URL must be https with a path")
    if parts.scheme == "http" and (host not in SIMPLEFIN_LOOPBACK or not loopback_stand_ins()):
        raise Refused("SimpleFIN credentials must travel over https")
    if not parts.username or not parts.password:
        raise Refused("the SimpleFIN access URL carries no user and password")
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    base = urllib.parse.urlunsplit((parts.scheme, netloc, parts.path.rstrip("/"), "", ""))
    raw = f"{urllib.parse.unquote(parts.username)}:{urllib.parse.unquote(parts.password)}"
    return base, base64.b64encode(raw.encode()).decode()


def simplefin_secrets(access_url: str) -> set[str]:
    """The access URL and the parts of it that open the bank data, as a message could show them."""
    _, auth = simplefin_parts(access_url)
    known = {access_url.rstrip("/"), auth.rstrip("=")}
    for pair in (urllib.parse.urlsplit(access_url).netloc.rpartition("@")[0], base64.b64decode(auth).decode()):
        # A short user name like "demo" is also an ordinary word, in names and in account IDs.
        known |= {pair, *(part for part, least in zip(pair.split(":", 1), (16, 6)) if len(part) >= least)}
    return known


def simplefin_claim(claim_url: str) -> str:
    parts = urllib.parse.urlsplit(claim_url) if isinstance(claim_url, str) else None
    if (parts is None or parts.scheme not in ("https", "http") or parts.query or parts.fragment
            or not parts.path or parts.username or parts.password):
        raise Refused("the SimpleFIN setup token does not name a claim URL")
    if parts.scheme == "http" and (parts.hostname not in SIMPLEFIN_LOOPBACK or not loopback_stand_ins()):
        raise Refused("the SimpleFIN setup token must be redeemed over https")
    status, raw = _bridge("POST", claim_url, {"Content-Length": "0"})
    if status != 200:
        raise BridgeError("SimpleFIN did not accept the setup token. It works once: make a new one and connect again.")
    access = raw.decode("utf-8", "replace").strip()
    simplefin_parts(access)
    return access


def simplefin_get(access_url: str, path: str, params: dict | None = None) -> dict:
    if path not in SIMPLEFIN_PATHS:
        raise Refused(f"SimpleFIN path not allowed: {path}")
    base, auth = simplefin_parts(access_url)
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    status, raw = _bridge("GET", url, {"Accept": "application/json", "Authorization": "Basic " + auth})
    if status != 200:
        raise SimpleFinError(status)
    try:
        payload = json.loads(raw)
    except ValueError:
        raise BridgeError(UNREADABLE) from None
    if not isinstance(payload, dict):
        raise BridgeError(UNREADABLE)
    return redact.answer(payload, simplefin_secrets(access_url))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise Refused(f"redirect refused ({code})")


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    _NoRedirect(),
    urllib.request.HTTPSHandler(context=ssl.create_default_context()),
)


def _send(method: str, url: str, data: bytes | None, headers: dict) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        resp = _OPENER.open(req, timeout=TIMEOUT)
    except urllib.error.HTTPError as exc:
        resp = exc
    except Refused:
        raise
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        # urllib wraps what goes wrong before the request is out; a missing answer comes as it is.
        raise (NotSent if isinstance(exc, urllib.error.URLError) else NetError)(redact.text(f"{method} {urllib.parse.urlsplit(url).hostname}: {reason}")) from None
    try:
        with resp:
            return resp.status, resp.read()
    except (OSError, http.client.HTTPException):
        raise CutOff(f"{method} {urllib.parse.urlsplit(url).hostname}: the answer could not be read") from None
