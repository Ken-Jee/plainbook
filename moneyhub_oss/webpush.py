from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import socket
import struct
import time
from urllib.parse import urlsplit

ALLOWED_HOSTS = ("web.push.apple.com", "fcm.googleapis.com", "updates.push.services.mozilla.com")
ALLOWED_SUFFIXES = (".push.apple.com", ".notify.windows.com", ".push.services.mozilla.com")
RECORD_SIZE = 4096
TTL_S = 12 * 3600
DEFAULT_SUB = "mailto:moneyhub@example.invalid"


class PushUnavailable(Exception):
    pass


class EndpointRefused(Exception):
    pass


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_dec(s: str) -> bytes:
    if not isinstance(s, str) or not s or len(s) > 2048:
        raise ValueError("bad base64url")
    s = s.strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _crypto():
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as e:
        raise PushUnavailable("the Python package 'cryptography' is not installed") from e
    return ec, hashes, serialization, decode_dss_signature, AESGCM


def available() -> tuple[bool, str]:
    try:
        _crypto()
    except PushUnavailable as e:
        return False, str(e)
    return True, "ok"


def valid_public_key(s: str | None) -> bool:
    try:
        raw = b64u_dec(s or "")
    except (ValueError, TypeError):
        return False
    return len(raw) == 65 and raw[0] == 4


def valid_auth(s: str | None) -> bool:
    try:
        return len(b64u_dec(s or "")) == 16
    except (ValueError, TypeError):
        return False


def host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host in ALLOWED_HOSTS or any(host.endswith(sfx) and len(host) > len(sfx) for sfx in ALLOWED_SUFFIXES)


def check_endpoint(url: str) -> tuple[str, int, str]:
    if not isinstance(url, str) or len(url) > 1024 or any(c in url for c in "\r\n\t "):
        raise EndpointRefused("bad endpoint")
    p = urlsplit(url)
    if p.scheme != "https":
        raise EndpointRefused("endpoint must be https")
    if p.username is not None or p.password is not None or "@" in p.netloc:
        raise EndpointRefused("endpoint must not carry user info")
    host = (p.hostname or "").lower()
    try:
        port = p.port or 443
    except ValueError:
        raise EndpointRefused("bad port")
    if port != 443:
        raise EndpointRefused("endpoint must use port 443")
    try:
        ipaddress.ip_address(host)
        raise EndpointRefused("endpoint must be a push service name, not an address")
    except ValueError:
        pass
    if not host_allowed(host):
        raise EndpointRefused("not a known push service")
    path = (p.path or "/") + (f"?{p.query}" if p.query else "")
    return host, port, path


def check_resolves_public(host: str, port: int = 443) -> None:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as e:
        raise OSError(f"cannot resolve the push service now ({type(e).__name__})") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise EndpointRefused("the push service resolved to a non-public address")


def generate_key() -> tuple[str, str]:
    ec, _, serialization, _, _ = _crypto()
    priv = ec.generate_private_key(ec.SECP256R1())
    d = priv.private_numbers().private_value.to_bytes(32, "big")
    return b64u(d), public_from_private(b64u(d))


def _load_private(b64: str):
    ec, *_ = _crypto()
    try:
        raw = b64u_dec(b64)
    except (ValueError, TypeError) as e:
        raise PushUnavailable("the VAPID key is not base64url") from e
    if len(raw) != 32:
        raise PushUnavailable("the VAPID key is not a 32-byte P-256 scalar")
    try:
        return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())
    except ValueError as e:
        raise PushUnavailable("the VAPID key is not a valid P-256 scalar") from e


def _point(pub) -> bytes:
    _, _, serialization, _, _ = _crypto()
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def public_from_private(private_b64: str) -> str:
    return b64u(_point(_load_private(private_b64).public_key()))


def vapid_header(endpoint: str, private_b64: str, sub: str = DEFAULT_SUB, now: float | None = None) -> str:
    ec, hashes, _, decode_dss_signature, _ = _crypto()
    priv = _load_private(private_b64)
    p = urlsplit(endpoint)
    claims = {"aud": f"{p.scheme}://{p.hostname}", "exp": int((now or time.time()) + 12 * 3600), "sub": sub}
    head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
    body = b64u(json.dumps(claims, separators=(",", ":")).encode())
    signing = f"{head}.{body}".encode()
    r, s = decode_dss_signature(priv.sign(signing, ec.ECDSA(hashes.SHA256())))
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"vapid t={head}.{body}.{b64u(sig)}, k={b64u(_point(priv.public_key()))}"


def _hmac(key: bytes, data: bytes) -> bytes:
    return hmac.new(key, data, hashlib.sha256).digest()


def encrypt(plaintext: bytes, ua_public_b64: str, auth_b64: str, *, as_private=None, salt: bytes | None = None,
            pad_to: int = 0) -> bytes:
    ec, _, _, _, AESGCM = _crypto()
    ua_public = b64u_dec(ua_public_b64)
    auth = b64u_dec(auth_b64)
    if len(ua_public) != 65 or ua_public[0] != 4 or len(auth) != 16:
        raise ValueError("bad subscription keys")
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    as_private = as_private or ec.generate_private_key(ec.SECP256R1())
    as_public = _point(as_private.public_key())
    salt = salt if salt is not None else os.urandom(16)
    ecdh = as_private.exchange(ec.ECDH(), ua_key)
    prk_key = _hmac(auth, ecdh)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    padding = max(0, pad_to - len(plaintext))
    record = plaintext + b"\x02" + b"\x00" * padding
    if len(record) + 16 > RECORD_SIZE:
        raise ValueError("payload too large for one record")
    header = salt + struct.pack("!IB", RECORD_SIZE, len(as_public)) + as_public
    return header + AESGCM(cek).encrypt(nonce, record, None)


def decrypt(body: bytes, ua_private, auth_b64: str) -> bytes:
    ec, _, _, _, AESGCM = _crypto()
    salt, rs, idlen = body[:16], *struct.unpack("!IB", body[16:21])
    as_public = body[21:21 + idlen]
    ua_public = _point(ua_private.public_key())
    as_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public)
    ecdh = ua_private.exchange(ec.ECDH(), as_key)
    ikm = _hmac(_hmac(b64u_dec(auth_b64), ecdh), b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    record = AESGCM(cek).decrypt(nonce, body[21 + idlen:], None)
    return record.rstrip(b"\x00")[:-1]


def https_transport(host: str, port: int, path: str, headers: dict, body: bytes, timeout: float = 15.0) -> int:
    import http.client
    import ssl
    check_resolves_public(host, port)
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        resp.read(4096)
        return resp.status
    finally:
        conn.close()


def send(sub: dict, payload: dict, private_b64: str, *, subject: str = DEFAULT_SUB, ttl: int = TTL_S, urgency: str = "normal",
         topic: str | None = None, transport=None) -> int:
    host, port, path = check_endpoint(sub["endpoint"])
    body = encrypt(json.dumps(payload, separators=(",", ":")).encode(), sub["p256dh"], sub["auth"], pad_to=256)
    headers = {
        "TTL": str(int(ttl)),
        "Urgency": urgency,
        "Content-Encoding": "aes128gcm",
        "Content-Type": "application/octet-stream",
        "Content-Length": str(len(body)),
        "Authorization": vapid_header(sub["endpoint"], private_b64, subject),
    }
    if topic:
        headers["Topic"] = topic[:32]
    return (transport or https_transport)(host, port, path, headers, body)
