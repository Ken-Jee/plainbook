from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from datetime import datetime, timezone

SCRYPT_N = 2 ** 14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_LEN = 32
MIN_PASSWORD = 8
MAX_N = 2 ** 20
MAX_R = 16
MAX_P = 4

LOCKOUT_LIMIT = 5
LOCKOUT_BASE_S = 30.0
LOCKOUT_CAP_S = 900.0
LOCKOUT_RESET_S = 3600.0


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def hash_password(password: str, *, salt: bytes | None = None, n: int = SCRYPT_N, r: int = SCRYPT_R,
                  p: int = SCRYPT_P) -> str:
    salt = secrets.token_bytes(16) if salt is None else salt
    raw = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=SCRYPT_LEN)
    return f"scrypt${n}${r}${p}${_b64(salt)}${_b64(raw)}"


def parse_verifier(encoded: str) -> tuple[int, int, int, bytes, bytes]:
    parts = (encoded or "").split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("expected scrypt$N$r$p$salt$hash")
    try:
        n, r, p = (int(x) for x in parts[1:4])
    except ValueError:
        raise ValueError("the scrypt cost is not a number") from None
    if n < 2 ** 12 or n > MAX_N or (n & (n - 1)):
        raise ValueError("scrypt N must be a power of two between 4096 and 1048576")
    if not 1 <= r <= MAX_R or not 1 <= p <= MAX_P:
        raise ValueError("scrypt r or p is out of range")
    try:
        return n, r, p, base64.b64decode(parts[4], validate=True), base64.b64decode(parts[5], validate=True)
    except Exception:
        raise ValueError("the salt or hash is not base64") from None


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        return False
    try:
        n, r, p, salt, want = parse_verifier(encoded)
    except ValueError:
        return False
    got = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=len(want) or SCRYPT_LEN)
    return hmac.compare_digest(got, want)


def pin_digest(pin: str) -> str:
    return hash_password(pin)


def check_pin(pin: str, encoded: str | None) -> bool:
    if not encoded:
        hash_password(pin)
        return False
    return verify_password(pin, encoded)


def verifier(cfg) -> str | None:
    if cfg.no_auth:
        return None
    if cfg.password_hash:
        return cfg.password_hash
    if cfg.password:
        return hash_password(cfg.password)
    return None


def check(password: str, encoded: str | None) -> bool:
    if not encoded:
        hash_password(password)
        return False
    return verify_password(password, encoded)


def mode(cfg) -> str:
    if cfg.no_auth:
        return "off"
    if cfg.password or cfg.password_hash:
        return "password"
    return "pin" if cfg.pin else "off"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).replace(microsecond=0).isoformat()


def _epoch(stamp: str | None) -> float | None:
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return None


class Lockout:
    def __init__(self, conn, limit: int = LOCKOUT_LIMIT, base: float = LOCKOUT_BASE_S, cap: float = LOCKOUT_CAP_S,
                 reset_after: float = LOCKOUT_RESET_S, now=time.time):
        self.conn = conn
        self.limit = limit
        self.base = base
        self.cap = cap
        self.reset_after = reset_after
        self.now = now

    def _row(self, ip: str):
        return self.conn.execute("SELECT failures, first_at, last_at, locked_until FROM login_attempts WHERE ip=?",
                                (ip,)).fetchone()

    def delay(self, failures: int) -> float:
        return min(self.base * 2 ** max(0, failures - self.limit), self.cap)

    def retry_after(self, ip: str) -> int:
        row = self._row(ip)
        until = _epoch(row["locked_until"]) if row else None
        if until is None or until <= self.now():
            return 0
        return max(1, int(until - self.now() + 0.999))

    def fail(self, ip: str) -> int:
        now = self.now()
        row = self._row(ip)
        fresh = row is None or (now - (_epoch(row["last_at"]) or 0)) > self.reset_after
        failures = 1 if fresh else int(row["failures"]) + 1
        first_at = _iso(now) if fresh else row["first_at"]
        locked = _iso(now + self.delay(failures)) if failures >= self.limit else None
        self.conn.execute("INSERT INTO login_attempts(ip, failures, first_at, last_at, locked_until) VALUES(?,?,?,?,?) "
                          "ON CONFLICT(ip) DO UPDATE SET failures=excluded.failures, first_at=excluded.first_at, "
                          "last_at=excluded.last_at, locked_until=excluded.locked_until",
                          (ip, failures, first_at, _iso(now), locked))
        return self.retry_after(ip)

    def clear(self, ip: str) -> None:
        self.conn.execute("DELETE FROM login_attempts WHERE ip=?", (ip,))

    def reset(self) -> None:
        self.conn.execute("DELETE FROM login_attempts")
