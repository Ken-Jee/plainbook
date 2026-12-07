
import re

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


def text(s: str) -> str:
    s = str(s)
    for value in sorted(_known, key=len, reverse=True):
        s = s.replace(value, "[REDACTED]")
    for pattern, repl in PATTERNS:
        s = pattern.sub(repl, s)
    return s
