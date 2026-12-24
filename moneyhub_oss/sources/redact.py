
import base64
import binascii
import re

_ADDRESS = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)[^\s/?#\"'<>]*@")
_HEADER = re.compile(r"(?i)(\bauthorization[\"']?\s*[:=]\s*[\"']?(?:basic|bearer)\s+)[^\s\"',;]+")
_BASIC = re.compile(r"(?ia)\b(basic\s+)([a-z0-9+/_-]{4,}=*)")
_BEARER = re.compile(r"(?ia)\b(bearer\s+)([a-z0-9._~+/-]{8,}=*)")
_BREAK = re.compile(r"[ \t]*[\r\n]+[ \t]*")
_known: set[str] = set()

_TOKEN = re.compile(
    r"(?i)\b(access|public|link|processor)-(sandbox|development|production)-"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_UUID = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_FIELD = re.compile(
    r"""(?i)(["']?(?:secret|client_id|access_token|public_token|link_token|plaid-secret|"""
    r"""plaid-client-id|account_number|routing_number|wire_routing)["']?"""
    r"""\s*[:=]\s*["']?)([^"'\s,;&}]+)""")
_HEX = re.compile(r"\b(?:[0-9a-f]{24}|[0-9a-f]{30})\b")
_DIGITS = re.compile(r"(?<![\d.])\d{8,17}(?![\d.])")

PATTERNS = [
    (_TOKEN, lambda m: f"{m.group(1)}-{m.group(2)}-[REDACTED]"),
    (_UUID, lambda m: "[REDACTED-UUID]"),
    (_FIELD, lambda m: m.group(1) + "[REDACTED]"),
    (_HEX, lambda m: "[REDACTED-ID]"),
    (_DIGITS, lambda m: "[REDACTED-NUM]"),
]


def register(value: str) -> None:
    if value and len(value) >= 6:
        _known.add(value)


def _basic(m) -> str:
    # "Basic Checking" is an account; "Basic dXNlcjpwYXNz" hides a user and password.
    token = m.group(2).rstrip("=").replace("-", "+").replace("_", "/")
    token = token[:-1] if len(token) % 4 == 1 else token
    try:
        plain = base64.b64decode(token + "=" * (-len(token) % 4))
    except (binascii.Error, ValueError):
        return m.group(0)
    return m.group(1) + "[REDACTED]" if b":" in plain and all(32 <= c < 127 for c in plain) else m.group(0)


def mask(s: str, known=()) -> str:
    """Text from outside without passwords: the known ones, any in a web address, and Basic or Bearer headers.
    Everything else stays as it is, so this is safe for names and descriptions too."""
    known = sorted(filter(None, known), key=lambda value: (-len(value), value))
    if known:
        s = re.sub("|".join(map(re.escape, known)), "[REDACTED]", s, flags=re.I)
    s = _ADDRESS.sub(r"\1[REDACTED]@", s)
    s = _HEADER.sub(r"\1[REDACTED]", s)
    s = _BASIC.sub(_basic, s)
    return _BEARER.sub(lambda m: m.group(1) + "[REDACTED]" if re.search("[0-9]", m.group(2)) else m.group(0), s)


def answer(value, known=()):
    """`mask` on every text in a bank's answer, before anything reads it. A password can go on over a line break;
    only then the lines are joined."""
    if isinstance(value, str):
        shown, line = mask(value, known), _BREAK.sub("", value)
        joined = line if line == value else mask(line, known)
        return shown if joined == line or joined == _BREAK.sub("", shown) else joined
    if isinstance(value, list):
        return [answer(v, known) for v in value]
    if isinstance(value, dict):
        return {k: answer(v, known) for k, v in value.items()}
    return value


def text(s: str) -> str:
    s = mask(str(s))
    for value in sorted(_known, key=len, reverse=True):
        s = s.replace(value, "[REDACTED]")
    for pattern, repl in PATTERNS:
        s = pattern.sub(repl, s)
    return s
