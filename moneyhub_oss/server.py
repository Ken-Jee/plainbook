from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .api import ApiError, Hub
from .config import Config
from . import auth, hubdb, logos
from .agents import audit as agent_audit, mcp as agent_mcp, query as agent_query, scopes as agent_scopes
from .agents import tokens as agent_tokens, tools as agent_tools
from .intake import uploads as fuploads
from .receipts import upload as rupload
from .views import queries as views_queries, store as views_store

STATIC = Path(__file__).parent / "static"
COOKIE = "mh_session"
COOKIE_DAYS = 400
PUBLIC_PATHS = {"/", "/index.html", "/manifest.webmanifest", "/sw.js", "/tokens.css", "/app.css", "/app.js", "/session.js", "/charts.css", "/charts.js", "/catsearch.js", "/seal.js",
                "/agents.html", "/agents.js",
                "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png", "/favicon.ico", "/connect.js",
                "/fonts/Inter-latin-var.woff2"}
TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".webmanifest": "application/manifest+json", ".png": "image/png", ".ico": "image/png", ".svg": "image/svg+xml",
         ".woff2": "font/woff2"}
MAX_BODY = 64 * 1024
UPLOAD_PATH = "/api/receipts/upload"
SESSION_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
AGENT_BASE = "/api/agent/v1"
MCP_PATH = "/mcp"
TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
VIEWS_PATH = re.compile(r"^/api/views(?:/(?P<id>[a-z0-9-]{1,40}))?(?:/(?P<action>data|undo|reset|revisions))?$")
OWNER_GRANT = agent_scopes.Grant.of(
    agent_scopes.Scope("transactions", "read", redaction="full"),
    agent_scopes.Scope("balances", "read", redaction="full"),
    agent_scopes.Scope("bills", "read", redaction="full"),
    agent_scopes.Scope("views", "read", redaction="full"),
    agent_scopes.Scope("views", "write", redaction="full"),
)


_ROUTE_RE = [(re.compile(r"^/api/views/[^/]+/(data|undo|reset|revisions)$"), r"/api/views/:id/\1"),
             (re.compile(r"^/api/views/[^/]+$"), "/api/views/:id"),
             (re.compile(r"^/api/receipts/(upload|tokens)$"), r"/api/receipts/\1"),
             (re.compile(r"^/api/files/upload$"), "/api/files/upload"),
             (re.compile(r"^/api/receipts/tokens/[^/]+/revoke$"), "/api/receipts/tokens/:id/revoke"),
             (re.compile(r"^/api/receipts/[^/]+/(photo|delete)$"), r"/api/receipts/:id/\1"),
             (re.compile(r"^/api/receipts/[^/]+$"), "/api/receipts/:id"),
             (re.compile(r"^/api/agents/(tokens|audit)$"), r"/api/agents/\1"),
             (re.compile(r"^/api/agents/tokens/[^/]+/revoke$"), "/api/agents/tokens/:id/revoke"),
             (re.compile(r"^/api/(transactions|merchants|merchant|category|folders|recurring|accounts|rules|goals|plan|bills|checks|taxonomy)/[^/]+$"), r"/api/\1/:id"),
             (re.compile(r"^/api/push/(subscribe|unsubscribe|prefs|test)$"), r"/api/push/\1")]


def _import_uploads(cfg: Config) -> None:
    """No jobs worker is running, so import waiting bank files here (the worker's lock keeps one importer at a time)."""
    try:
        fuploads.run(cfg)
    except Exception as e:  # the upload's result file says what went wrong; this only keeps the server quiet
        print(f"uploads: {type(e).__name__}", file=sys.stderr)


def route_template(path: str) -> str:
    for rx, repl in _ROUTE_RE:
        if rx.match(path):
            return rx.sub(repl, path)
    return path if path.startswith("/api/") and path.count("/") <= 2 else ("/api/…" if path.startswith("/api/") else "/…")


def origin_key(value: str) -> str:
    parts = urlsplit((value or "").strip().rstrip("/").lower())
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def log_host(value: str) -> str:
    host = re.sub(r"[^A-Za-z0-9.:-]", "", value or "")[:64]
    return host or "-"


def trusted_peer(cfg: Config, peer: str) -> bool:
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return False
    addrs = (addr, addr.ipv4_mapped) if addr.version == 6 and addr.ipv4_mapped else (addr,)
    for entry in cfg.trusted_proxy_from:
        try:
            net = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            continue
        for candidate in addrs:
            if candidate.version == net.version and candidate in net:
                return True
    return False


def warn_origins(origins: tuple[str, ...]) -> None:
    for entry in origins:
        if not origin_key(entry):
            sys.stderr.write(f"plainbook: MONEYHUB_ORIGINS entry {log_host(entry)} has no scheme and is ignored\n")


def asset_version() -> str:
    h = hashlib.sha256()
    for p in sorted(STATIC.iterdir()):
        if p.is_file() and p.suffix in (".html", ".css", ".js", ".webmanifest"):
            h.update(p.name.encode())
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


def connect_csp(nonce: str) -> str:
    return (f"default-src 'self' https://cdn.plaid.com/; img-src 'self' data: https://cdn.plaid.com/; "
            f"style-src 'self' 'unsafe-inline'; style-src-elem 'self' 'unsafe-inline'; style-src-attr 'unsafe-inline'; "
            f"script-src 'self' 'nonce-{nonce}' https://cdn.plaid.com/link/v2/stable/link-initialize.js; frame-src https://cdn.plaid.com/; "
            f"connect-src 'self' https://production.plaid.com/ https://sandbox.plaid.com/; base-uri 'none'; form-action 'self'")


APP_CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
           "script-src 'self'; connect-src 'self'; manifest-src 'self'; base-uri 'none'; form-action 'self'")


PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto", "Forwarded", "X-Real-IP", "Via",
                 "X-Forwarded-Server", "X-Forwarded-Port", "CF-Connecting-IP", "True-Client-IP")


def _loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RateLimiter:
    def __init__(self, limit: int, window: int):
        self.limit, self.window = limit, window
        self.hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.time()
        q = [t for t in self.hits.get(key, []) if now - t < self.window]
        if len(q) >= self.limit:
            self.hits[key] = q
            return False
        q.append(now)
        self.hits[key] = q
        return True

    def retry_after(self, key: str) -> int:
        now = time.time()
        q = [t for t in self.hits.get(key, []) if now - t < self.window]
        if not q:
            return 1
        return max(1, int(q[0] + self.window - now) + 1)


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        warn_origins(cfg.origins)
        self.hub = Hub(cfg)
        if cfg.agent_audit_days:
            try:
                agent_audit.prune(self.hub.hub, cfg.agent_audit_days)
            except agent_audit.AuditError as exc:
                print(exc, file=sys.stderr)
        self.version = asset_version()
        self.pin_hash = auth.pin_digest(cfg.pin) if cfg.pin else None
        self.password = auth.verifier(cfg)
        self.auth_mode = auth.mode(cfg)
        self.setup_lock = threading.Lock()
        overridden = False
        with self.hub.lock:
            made = hubdb.get_setting(self.hub.hub, auth.APP_PASSWORD_SETTING)
            if made and auth.configured(cfg):
                # A sign-in in the server's settings wins, and the app's password is removed for good: if that
                # setting is later emptied, the server asks for a new password with a setup code instead of quietly
                # going back to an old one. Every sign-in made with the old password ends.
                self.hub.hub.execute("DELETE FROM settings WHERE key=?", (auth.APP_PASSWORD_SETTING,))
                self.hub.hub.commit()
                overridden = True
        if overridden:
            sys.stderr.write("plainbook: sign-in is set in the server's settings, so the password made in the app was "
                             "removed and everyone signed in with it was signed out\n")
        if not auth.configured(cfg):
            # No sign-in in the server's settings: a password made in the app, or first-run setup.
            self.password, self.auth_mode = (made, "password") if made else (None, "setup")
        if self.auth_mode != "setup":
            auth.clear_setup_code(cfg.data_dir)
        self.key = self._load_key(fresh=overridden)
        self.limiter = RateLimiter(limit=6, window=60)
        # Wrong setup codes are only slowed down, per address and never from this computer: a 60-bit code can't be
        # guessed at that pace, and a lock would let anyone keep the owner from setting up a fresh server.
        self.setup_limiter = RateLimiter(limit=10, window=60)
        self.agent_limiter = RateLimiter(limit=cfg.agent_rate, window=60)
        self.lockout = auth.Lockout(self.hub.hub)
        self.pages = {}
        for name in ("index.html", "sw.js", "connect.html", "agents.html"):
            if (STATIC / name).is_file():
                self.pages[name] = (STATIC / name).read_text().replace("__VERSION__", self.version).encode()

    def _load_key(self, fresh: bool = False) -> bytes:
        p = self.cfg.session_key
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # An empty file is a first start that was cut off: it never held a key. Any content stays as it is.
        if p.exists() and p.stat().st_size and not fresh:
            return p.read_bytes()
        key = secrets.token_bytes(32)
        new = p.with_suffix(".key.new")
        new.unlink(missing_ok=True)  # one left by a stopped start may be open to others
        fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(new, p)
        return key

    def issue(self) -> str:
        ts = str(int(time.time()))
        nonce = secrets.token_hex(8)
        msg = f"{ts}.{nonce}"
        sig = hmac.new(self.key, msg.encode(), hashlib.sha256).hexdigest()
        return f"{msg}.{sig}"

    def valid(self, token: str | None) -> bool:
        if self.cfg.no_auth:
            return True
        if self.auth_mode == "setup":
            return False
        if not token or token.count(".") != 2:
            return False
        ts, nonce, sig = token.split(".")
        good = hmac.new(self.key, f"{ts}.{nonce}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good, sig):
            return False
        try:
            return time.time() - int(ts) < COOKIE_DAYS * 86400
        except ValueError:
            return False

    def check_pin(self, pin: str) -> bool:
        return auth.check_pin(pin, self.pin_hash)

    def check_password(self, password: str) -> bool:
        return auth.check(password, self.password)

    def create_password(self, code, password) -> tuple[int, dict]:
        """First run: the setup code proves the visitor can see the server; the password is kept only as a hash."""
        if not isinstance(password, str) or len(password) < auth.MIN_PASSWORD:
            return 400, {"error": f"use at least {auth.MIN_PASSWORD} characters"}
        if len(password) > 1024:
            return 400, {"error": "that password is too long"}
        with self.setup_lock:
            if self.auth_mode != "setup":
                return 409, {"error": "a password is set already; sign in"}
            if not auth.check_setup_code(self.cfg.data_dir, code):
                return 401, {"error": "wrong setup code"}
            verifier = auth.hash_password(password)
            with self.hub.lock:
                hubdb.set_setting(self.hub.hub, auth.APP_PASSWORD_SETTING, verifier)
                self.hub.hub.commit()
            self.password, self.auth_mode = verifier, "password"
            auth.clear_setup_code(self.cfg.data_dir)
            self.key = self._load_key(fresh=True)  # sign-ins from before (another password) stay ended
        return 200, {"ok": True, "auth": "password"}

    def check_secret(self, value: str) -> bool:
        if self.auth_mode == "password":
            return self.check_password(value)
        if self.auth_mode == "pin":
            return self.check_pin(value)
        return False


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = "moneyhub"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if os.environ.get("MONEYHUB_LOG"):
            super().log_message("%s %s", self.command, route_template(urlsplit(self.path).path))

    def _secure(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _token(self) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        return c[COOKIE].value if COOKIE in c else None

    def _origin_check(self, allow_none: bool = True) -> tuple[bool, str]:
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None:
            if site.strip().lower() in (("same-origin", "none") if allow_none else ("same-origin",)):
                return True, "the fetch metadata says the request is same origin"
            return False, "the fetch metadata says the request came from another site"
        origin = (self.headers.get("Origin") or self.headers.get("Referer") or "").strip()
        netloc = urlsplit(origin).netloc.lower()
        if not netloc:
            return False, "no fetch metadata and no origin header"
        if netloc == (self.headers.get("Host") or "").lower():
            return True, "the origin host is this host"
        allowed = {k for k in map(origin_key, self.app.cfg.origins) if k}
        if origin_key(origin) in allowed:
            return True, "the origin host is in the allowlist"
        return False, "the origin host is not this host and not in the allowlist"

    def _login_origin_check(self) -> tuple[bool, str]:
        site = self.headers.get("Sec-Fetch-Site")
        if site is None:
            return True, "no fetch metadata"
        if site.strip().lower() in ("same-origin", "none"):
            return True, "the fetch metadata says the request is same origin"
        return False, "the fetch metadata says the request came from another site"

    def _direct_local(self, path: str) -> bool:
        """With sign-in off, another host name means a web page pointed its own name at this computer."""
        if any(self.headers.get(h) is not None for h in PROXY_HEADERS):
            return False
        keyed = path in (UPLOAD_PATH, MCP_PATH) or path == AGENT_BASE or path.startswith(AGENT_BASE + "/")
        if keyed and self.headers.get("Authorization") is not None:
            return True  # The key itself is checked.
        return bool(re.fullmatch(r"(localhost|127\.0\.0\.1|\[::1\])(:[0-9]{1,5})?", (self.headers.get("Host") or "").strip().lower()))

    def _origin_host(self) -> str:
        origin = (self.headers.get("Origin") or self.headers.get("Referer") or "").strip()
        return log_host(urlsplit(origin).netloc.lower())

    def _refuse(self, status: int, error: str, reason: str) -> None:
        line = f"plainbook: refused {self.command} {route_template(urlsplit(self.path).path)}: {reason} (origin host {self._origin_host()})"
        sys.stderr.write(re.sub(r"[\x00-\x1f\x7f-\x9f]", "", line) + "\n")
        return self._json(status, {"error": error})

    def _locked(self, ip: str, wait: int, message: str) -> None:
        return self._json(429, {"error": message}, {"Retry-After": str(wait)})

    def _client_ip(self) -> str:
        peer = self.client_address[0]
        if self.app.cfg.trusted_proxy and trusted_peer(self.app.cfg, peer):
            values = self.headers.get_all("X-Forwarded-For") or []
            if values:
                hop = values[-1].split(",")[-1].strip()
                try:
                    return str(ipaddress.ip_address(hop))
                except ValueError:
                    pass
        return peer

    def _login_attempt(self, ip: str) -> None:
        with self.app.hub.lock:
            wait = self.app.lockout.retry_after(ip)
        if wait:
            return self._locked(ip, wait, f"too many attempts; try again in {wait}s")
        if not self.app.limiter.allow(ip):
            return self._locked(ip, 60, "too many attempts; wait a minute")
        try:
            body = self._body()
            value = body.get("password") if "password" in body else body.get("pin")
            if value is not None and not isinstance(value, str):
                raise ValueError("the password must be a string")
            value = value or ""
        except (ValueError, json.JSONDecodeError) as e:
            return self._json(400, {"error": str(e)})
        if self.app.auth_mode == "setup":
            return self._json(409, {"error": "no password yet; create one first"})
        if self.app.cfg.no_auth or self.app.check_secret(value):
            with self.app.hub.lock:
                self.app.lockout.clear(ip)
            return self._json(200, {"ok": True, "auth": self.app.auth_mode},
                              {"Set-Cookie": self._cookie_header(self.app.issue())})
        with self.app.hub.lock:
            wait = self.app.lockout.fail(ip)
        if wait:
            sys.stderr.write(f"plainbook: sign-in locked for {wait}s from {ip}\n")
            return self._locked(ip, wait, f"too many attempts; try again in {wait}s")
        sys.stderr.write(f"plainbook: wrong {self.app.auth_mode} from {ip}\n")
        return self._json(401, {"error": "wrong password" if self.app.auth_mode == "password" else "wrong PIN"})

    def _setup_attempt(self, ip: str) -> None:
        """Setup codes are paced per address (not from this computer) and never lock anyone out."""
        if not _loopback(ip) and not self.app.setup_limiter.allow(ip):
            return self._locked(ip, self.app.setup_limiter.retry_after(ip), "too many attempts; wait a minute")
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError) as e:
            return self._json(400, {"error": str(e)})
        status, out = self.app.create_password(body.get("code"), body.get("password"))
        if status == 200:
            sys.stderr.write("plainbook: a password was created in the app; first-run setup is closed\n")
            return self._json(200, out, {"Set-Cookie": self._cookie_header(self.app.issue())})
        if status == 401:
            sys.stderr.write(f"plainbook: wrong setup code from {ip}\n")
        return self._json(status, out)

    def _cookie_header(self, token: str, clear: bool = False) -> str:
        age = 0 if clear else COOKIE_DAYS * 86400
        secure = "; Secure" if self._secure() else ""
        return f"{COOKIE}={'' if clear else token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax{secure}"

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None, cache: str = "no-store", csp: str = APP_CSP) -> None:
        self.send_response(status)
        if status >= 400:
            self.send_header("Connection", "close")
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy", csp)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: object, extra: dict | None = None) -> None:
        self._send(status, json.dumps(payload, separators=(",", ":")).encode(), "application/json; charset=utf-8", extra)

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ValueError("bad content length")
        if n < 0 or n > MAX_BODY:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("object expected")
        return data

    def _static(self, path: str) -> None:
        name = "index.html" if path == "/" else path.lstrip("/")
        if name == "favicon.ico":
            name = "icon-192.png"
        if name in self.app.pages:
            body = self.app.pages[name]
        else:
            f = STATIC / name
            if not f.is_file() or ".." in name:
                return self._json(404, {"error": "not found"})
            body = f.read_bytes()
        ctype = TYPES.get(Path(name).suffix, "application/octet-stream")
        versioned = parse_qs(urlsplit(self.path).query).get("v")
        cache = "public, max-age=31536000, immutable" if versioned else "no-cache"
        extra = {"Service-Worker-Allowed": "/"} if name == "sw.js" else None
        self._send(200, body, ctype, extra, cache)

    def _upload(self, query: dict) -> None:
        cfg = self.app.cfg
        if not cfg.receipts:
            return self._json(404, {"error": "not found"})
        if self.command != "POST":
            return self._json(405, {"error": "method not allowed"})
        token_id = None
        auth = self.headers.get("Authorization")
        if auth is not None:
            scheme, _, raw = auth.partition(" ")
            row = self.app.hub.receipt_token(raw.strip()) if scheme.lower() == "bearer" and raw.strip() else None
            if not row or row["revoked_at"]:
                return self._json(401, {"error": "upload token not valid"})
            token_id = row["id"]
        else:
            if not self.app.valid(self._token()):
                return self._json(401, {"error": "sign in"})
            ok, reason = self._origin_check(allow_none=False)
            if not ok:
                return self._refuse(403, "cross-site request refused", reason)
        mime = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if mime not in rupload.TYPES:
            return self._json(415, {"error": "send a JPEG, PNG, HEIC or PDF"})
        if self.headers.get("Transfer-Encoding"):
            return self._json(411, {"error": "length required"})
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._json(411, {"error": "length required"})
        if length <= 0:
            return self._json(400, {"error": "empty upload"})
        if length > rupload.MAX_BYTES:
            return self._json(413, {"error": "a receipt photo can be at most 15 MB"})
        session = query.get("session")
        if session is not None and not SESSION_RE.fullmatch(session):
            return self._json(400, {"error": "bad session"})
        if shutil.disk_usage(cfg.data_dir).free < cfg.receipts_min_free_mb * 1024 * 1024:
            return self._json(507, {"error": "server storage nearly full"})
        try:
            self.app.hub.receipt_upload_allowed(token_id)
            self.connection.settimeout(120)
            tmp, sha = rupload.receive(self.rfile, length, mime, cfg.data_dir)
            res = self.app.hub.receipt_upload(tmp, mime, length, sha, token_id, session)
        except (rupload.UploadError, ApiError) as e:
            return self._json(e.status, {"error": e.message})
        except TimeoutError:
            return self._json(408, {"error": "upload timed out"})
        return self._json(201, res)

    def _file_upload(self, query: dict) -> None:
        from .sources import presets
        cfg = self.app.cfg
        if not self.app.valid(self._token()):
            return self._json(401, {"error": "sign in"})
        ok, reason = self._origin_check(allow_none=False)
        if not ok:
            return self._refuse(403, "cross-site request refused", reason)
        name = query.get("name") or ""
        if not fuploads.kind(name):
            return self._json(415, {"error": "send a CSV, OFX or QFX file"})
        account = (query.get("account") or "").strip() or None
        if account and (len(account) > 80 or not account.isprintable()):
            return self._json(400, {"error": "invalid account nickname"})
        preset = query.get("preset") or None
        if preset is not None and preset not in presets.BY_NAME:
            return self._json(400, {"error": "unknown preset"})
        if self.headers.get("Transfer-Encoding"):
            return self._json(411, {"error": "length required"})
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._json(411, {"error": "length required"})
        if length <= 0:
            return self._json(400, {"error": "empty upload"})
        if length > cfg.intake_max_mb * 1024 * 1024:
            return self._json(413, {"error": f"a bank file can be at most {cfg.intake_max_mb} MB"})
        try:
            self.connection.settimeout(120)
            rid = fuploads.receive(self.rfile, length, name, preset, cfg.data_dir, account=account)
        except fuploads.UploadError as e:
            return self._json(e.status, {"error": e.message})
        except TimeoutError:
            return self._json(408, {"error": "upload timed out"})
        worker = fuploads.worker_running(cfg.data_dir)
        if not worker:
            threading.Thread(target=_import_uploads, args=(cfg,), daemon=True).start()
        return self._json(201, {"id": rid, "state": "queued", "worker": worker})

    def _agent_token(self):
        header = self.headers.get("Authorization")
        if header is None:
            if self._token() is not None:
                return None, "agent routes take a bearer token, not a session cookie"
            return None, "bearer token required"
        scheme, _, raw = header.partition(" ")
        if scheme.strip().lower() != "bearer" or not raw.strip():
            return None, "send the token as: Authorization: Bearer mha_..."
        row = agent_tokens.verify(self.app.hub.hub, raw.strip())
        if row is None:
            return None, "that agent token is unknown, expired or revoked"
        return row, None

    def _agent_denied(self, grant: dict, name: str, tool=None) -> None:
        agent_audit.record(self.app.hub.hub, grant["id"], (name or "(empty)")[:64],
                           tool.data_type if tool else "unknown", tool.mode if tool else "unknown", False, 0)

    def _agent_call(self, name: str, grant: dict):
        if not TOOL_NAME_RE.fullmatch(name):
            self._agent_denied(grant, agent_audit.unknown_tool(name))
            return self._json(404, {"error": "no such tool"})
        try:
            tool = agent_tools.get(name)
        except agent_tools.ToolUnknown:
            self._agent_denied(grant, agent_audit.unknown_tool(name))
            return self._json(404, {"error": "no such tool"})
        if self.command != "POST":
            self._agent_denied(grant, tool.name, tool)
            return self._json(405, {"error": "method not allowed"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length and not (self.headers.get("Content-Type") or "").startswith("application/json"):
            self._agent_denied(grant, tool.name, tool)
            return self._json(415, {"error": "json only"})
        try:
            body = self._body()
        except (ValueError, json.JSONDecodeError) as e:
            agent_audit.record(self.app.hub.hub, grant["id"], tool.name, tool.data_type, tool.mode, False, 0)
            return self._json(400, {"error": f"bad body: {e}"})
        try:
            outcome = agent_mcp.call_tool(self.app.hub, grant, name, body)
        except Exception:
            try:
                agent_audit.record(self.app.hub.hub, grant["id"], tool.name, tool.data_type, tool.mode, True, 0)
            except Exception:
                pass
            return self._json(500, {"error": "the tool failed"})
        if outcome.status != 200:
            return self._json(outcome.status, {"error": outcome.message, "tool": tool.name})
        return self._json(200, outcome.payload)

    def _agent(self, path: str, query: dict):
        token, error = self._agent_token()
        if token is None:
            return self._json(401, {"error": error}, {"WWW-Authenticate": "Bearer"})
        rest = path[len(AGENT_BASE):]
        wait = None if self.app.agent_limiter.allow(f"agent:{token['id']}") else self.app.agent_limiter.retry_after(f"agent:{token['id']}")
        if wait is not None:
            name, tool = "(rate limit)", None
            if rest.startswith("/call/"):
                name = unquote(rest[len("/call/"):])
                try:
                    tool = agent_tools.get(name)
                except agent_tools.ToolUnknown:
                    tool = None
                    name = agent_audit.unknown_tool(name)
            self._agent_denied(token, name, tool)
            return self._json(429, {"error": f"rate limit: {self.app.agent_limiter.limit} calls a minute"},
                              {"Retry-After": str(wait)})
        if rest in ("", "/"):
            return self._json(404, {"error": "not found"})
        if rest == "/tools":
            if self.command != "GET":
                return self._json(405, {"error": "method not allowed"})
            listed = agent_tools.listed(token["scopes"])
            return self._json(200, {"tools": [{"name": t.name, "data_type": t.data_type, "mode": t.mode,
                                               "input_schema": t.input_schema, "output": t.output} for t in listed],
                                    "count": len(listed)})
        if rest == "/openapi.json":
            if self.command != "GET":
                return self._json(405, {"error": "method not allowed"})
            return self._json(200, agent_tools.openapi())
        if rest.startswith("/call/"):
            return self._agent_call(unquote(rest[len("/call/"):]), token)
        return self._json(404, {"error": "not found"})

    def _mcp_origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if origin is None:
            return True
        origin = origin.strip()
        if not origin or origin.lower() == "null":
            return False
        parts = urlsplit(origin)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            return False
        if host in ("localhost", "127.0.0.1", "::1"):
            return True
        return origin.rstrip("/").lower() in self.app.cfg.origins

    def _mcp(self):
        if self.command != "POST":
            return self._send(405, b"", "application/json", {"Allow": "POST"})
        if not self._mcp_origin_ok():
            return self._json(403, {"error": "cross-site request refused"})
        token, error = self._agent_token()
        if token is None:
            return self._json(401, {"error": error}, {"WWW-Authenticate": "Bearer"})
        wait = None if self.app.agent_limiter.allow(f"agent:{token['id']}") else self.app.agent_limiter.retry_after(f"agent:{token['id']}")
        if wait is not None:
            self._agent_denied(token, "(rate limit)")
            return self._json(429, agent_mcp.error_object(None, -32000, f"rate limit: {self.app.agent_limiter.limit} calls a minute"),
                              {"Retry-After": str(wait)})
        mime = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if mime != "application/json":
            return self._json(415, {"error": "json only"})
        if self.headers.get("Transfer-Encoding"):
            return self._json(411, {"error": "length required"})
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._json(411, {"error": "length required"})
        if length <= 0:
            return self._json(400, agent_mcp.error_object(None, agent_mcp.PARSE_ERROR, "Parse error"))
        if length > MAX_BODY:
            return self._json(413, {"error": "body too large"})
        raw = self.rfile.read(length)
        try:
            message = json.loads(raw)
        except ValueError:
            return self._json(400, agent_mcp.error_object(None, agent_mcp.PARSE_ERROR, "Parse error"))
        response = agent_mcp.handle(self.app.hub, token, message)
        if response is None:
            return self._send(202, b"", "application/json")
        return self._json(200, response)

    def _views(self, path: str) -> None:
        match = VIEWS_PATH.fullmatch(path)
        if match is None:
            return self._json(404, {"error": "not found"})
        view_id = match.group("id")
        action = match.group("action")
        if action is None:
            if self.command not in ("GET", "HEAD"):
                return self._json(405, {"error": "method not allowed"}, {"Allow": "GET, HEAD"})
        elif action in ("data", "revisions"):
            if self.command not in ("GET", "HEAD"):
                return self._json(405, {"error": "method not allowed"}, {"Allow": "GET, HEAD"})
        elif self.command != "POST":
            return self._json(405, {"error": "method not allowed"}, {"Allow": "POST"})
        try:
            if view_id is None:
                rows = views_store.list(self.app.hub.hub)
                return self._json(200, {"views": rows, "count": len(rows)})
            if action is None:
                return self._json(200, views_store.get(self.app.hub.hub, view_id))
            if action == "data":
                view = views_store.get(self.app.hub.hub, view_id)
                query = agent_query.Query(self.app.hub, OWNER_GRANT)
                data = views_queries.render(query, view["layout"])
                return self._json(200, {"view": {"id": view["id"], "name": view["name"], "revision": view["revision"]}, **data})
            if action == "revisions":
                rows = views_store.revisions(self.app.hub.hub, view_id)
                listed = [{"revision": row["revision"], "at": row["at"], "by": row["by"], "token_id": row["token_id"]}
                          for row in rows]
                return self._json(200, {"revisions": listed, "count": len(listed)})
            if action == "undo":
                saved = views_store.undo(self.app.hub.hub, view_id, "owner")
                return self._json(200, {"view": saved, "summary": f"revision {saved['revision']} restored"})
            saved = views_store.reset(self.app.hub.hub, view_id, "owner")
            return self._json(200, {"view": saved, "summary": "view reset"})
        except KeyError:
            return self._json(404, {"error": "no such view"})
        except agent_query.AgentDenied as exc:
            return self._json(403, {"error": str(exc)})
        except views_store.StoreLimit as exc:
            return self._json(409, {"error": str(exc)})
        except (views_store.StoreError, views_queries.QueryError, agent_query.AgentInputError) as exc:
            return self._json(400, {"error": str(exc)})

    def _dispatch(self) -> None:
        url = urlsplit(self.path)
        path = unquote(url.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        ip = self._client_ip()
        if self.app.cfg.no_auth and path != "/api/health" and not self._direct_local(path):
            return self._refuse(403, "cross-site request refused", "sign-in is off, so only direct local requests are answered")
        if path == UPLOAD_PATH:
            return self._upload(query)
        if path == MCP_PATH:
            return self._mcp()
        if path.startswith(AGENT_BASE) and (len(path) == len(AGENT_BASE) or path[len(AGENT_BASE)] == "/"):
            return self._agent(path, query)
        if path.startswith("/api/") and self.headers.get("Authorization") is not None:
            return self._json(401, {"error": "upload tokens work only for receipt uploads"})
        if path == fuploads.PATH and self.command == "POST":
            return self._file_upload(query)
        if path == "/api/health":
            return self._json(200, {"ok": True, "version": self.app.version})
        if path == "/api/passkeys/status" and self.command == "GET":
            # Passkeys exist only in the native server (rust/crates/server/src/passkey.rs); the page asks either way.
            return self._json(200, {"enabled": False, "registered": False})
        if path == "/api/login":
            if self.command == "GET":
                return self._json(200, {"auth": self.app.auth_mode, "min_length": auth.MIN_PASSWORD,
                                        "signed_in": self.app.valid(self._token())})
            if self.command == "POST":
                ok, reason = self._login_origin_check()
                if not ok:
                    return self._refuse(403, "cross-site request refused", reason)
                if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                    return self._refuse(415, "json only", "the body is not json")
                return self._login_attempt(ip)
        if path == "/api/setup" and self.command == "POST":
            ok, reason = self._login_origin_check()
            if not ok:
                return self._refuse(403, "cross-site request refused", reason)
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._refuse(415, "json only", "the body is not json")
            return self._setup_attempt(ip)
        if path == "/api/logout" and self.command == "POST":
            ok, reason = self._origin_check()
            if not ok:
                return self._refuse(403, "cross-site request refused", reason)
            return self._json(200, {"ok": True}, {"Set-Cookie": self._cookie_header("", clear=True)})
        if path.startswith("/api/"):
            if not self.app.valid(self._token()):
                return self._json(401, {"error": "sign in"})
            if self.command in ("POST", "PUT", "PATCH", "DELETE"):
                ok, reason = self._origin_check()
                if not ok:
                    return self._refuse(403, "cross-site request refused", reason)
                if not (self.headers.get("Content-Type") or "").startswith("application/json") and int(self.headers.get("Content-Length") or 0):
                    return self._refuse(415, "json only", "the body is not json")
            try:
                body = self._body() if self.command in ("POST", "PUT", "PATCH", "DELETE") else None
            except (ValueError, json.JSONDecodeError) as e:
                return self._json(400, {"error": f"bad body: {e}"})
            if path == "/api/views" or path.startswith("/api/views/"):
                return self._views(path)
            status, payload = self.app.hub.handle(self.command, path, query, body, self.headers.get("Idempotency-Key"))
            if isinstance(payload, tuple) and len(payload) == 2 and isinstance(payload[1], bytes):
                return self._send(status, payload[1], payload[0], {"Content-Disposition": "inline"})
            return self._json(status, payload)
        if path.startswith("/logos/"):
            if self.command not in ("GET", "HEAD"):
                return self._json(405, {"error": "method not allowed"})
            if not self.app.valid(self._token()):
                return self._json(401, {"error": "sign in"})
            hit = logos.cached_file(self.app.cfg.data_dir, path[len("/logos/"):])
            if not hit:
                return self._json(404, {"error": "not found"})
            return self._send(200, hit[0], hit[1], cache="private, max-age=86400")
        if self.command in ("GET", "HEAD") and path == "/agents":
            page = self.app.pages.get("agents.html")
            if not page:
                return self._json(404, {"error": "not found"})
            return self._send(200, page, "text/html; charset=utf-8")
        if self.command in ("GET", "HEAD") and path == "/connect":
            page = self.app.pages.get("connect.html")
            if not page:
                return self._json(404, {"error": "not found"})
            nonce = secrets.token_urlsafe(18)
            return self._send(200, page.replace(b"__NONCE__", nonce.encode()), "text/html; charset=utf-8", cache="no-store",
                              csp=connect_csp(nonce))
        if self.command in ("GET", "HEAD") and (path in PUBLIC_PATHS):
            return self._static(path)
        if self.command in ("GET", "HEAD") and not path.startswith("/api/"):
            return self._static("/")
        return self._json(405, {"error": "method not allowed"})

    def _safe(self) -> None:
        try:
            self._dispatch()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            sys.stderr.write(f"plainbook: {type(e).__name__} in {self.command} {route_template(urlsplit(self.path).path)}\n")
            try:
                if isinstance(e, sqlite3.OperationalError) and "disk is full" in str(e):
                    self._json(507, {"error": "The disk is full. Free some space, then try again."})
                else:
                    self._json(500, {"error": f"server error ({type(e).__name__})"})
            except Exception:
                pass

    def do_GET(self): self._safe()
    def do_HEAD(self): self._safe()
    def do_POST(self): self._safe()
    def do_PUT(self): self._safe()
    def do_PATCH(self): self._safe()
    def do_DELETE(self): self._safe()


def setup_banner(code: str) -> str:
    return (f"plainbook: no password yet. Open the app and enter this setup code to create one: {code}\n"
            "plainbook: (it works once; `plainbook setup-code` makes a new one)")


def make_server(cfg: Config) -> ThreadingHTTPServer:
    app = App(cfg)
    handler = type("BoundHandler", (Handler,), {"app": app})
    ThreadingHTTPServer.request_queue_size = 64
    srv = ThreadingHTTPServer((cfg.bind, cfg.port), handler)
    srv.daemon_threads = True
    srv.app = app  # type: ignore[attr-defined]
    return srv


def serve(cfg: Config) -> None:
    srv = make_server(cfg)
    host, port = srv.server_address[:2]
    print(f"Plainbook listening on http://{host}:{port} (assets v{srv.app.version}, auth={srv.app.auth_mode})", flush=True)
    if srv.app.auth_mode == "setup":
        print(setup_banner(auth.make_setup_code(cfg.data_dir)), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.app.hub.close()
