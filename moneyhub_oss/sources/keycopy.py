"""A copy of the bank key that the owner can bring back after a reinstall (see platform::key_copy in Rust).

The sync helper wraps the bank key under a recovery code the browser made and showed once. Only the wrapped copy is
kept, in the bank data beside the connections it opens, so it travels with backups and is useless without the code.
The code reaches the helper sealed by the browser (setup.py); the web server only relays it, and the bank key itself
never leaves the helper."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

ID = "code"  # one recovery code at a time; the row id, kind and wrap label are all "code"
INFO = b"plainbook bank key copy v1 code"
AAD = "plainbook bank key copy v1|code|code|{fingerprint}"
CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"  # 5 bits a symbol
CODE_LEN = 28  # 140 bits, shown as 7 groups of 4
B64_RE = re.compile(r"[A-Za-z0-9_-]+")


class CopyError(Exception):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text, limit: int) -> bytes:
    if not isinstance(text, str) or not 0 < len(text) <= limit or not B64_RE.fullmatch(text):
        raise CopyError("the sealed copy is malformed")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except ValueError:
        raise CopyError("the sealed copy is malformed") from None


def secret(text) -> bytes:
    """The recovery code's 28 symbols, read forgivingly (any case, spaces or dashes)."""
    code = "".join(c for c in str(text or "") if c.isascii() and c.isalnum()).upper()
    if len(code) != CODE_LEN or any(c not in CODE_ALPHABET for c in code):
        raise CopyError("that isn't a recovery code: it has 28 letters and numbers, in groups of 4")
    return code.encode()


def _key(owner: bytes, salt: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=INFO).derive(owner)


def wrap(bank_key: str, owner: bytes, fingerprint: str) -> str:
    salt, iv = os.urandom(32), os.urandom(12)
    ct = AESGCM(_key(owner, salt)).encrypt(iv, bank_key.strip().encode(), AAD.format(fingerprint=fingerprint).encode())
    return json.dumps({"v": 1, "salt": _b64(salt), "iv": _b64(iv), "ct": _b64(ct)}, separators=(",", ":"))


def unwrap(blob: str, owner: bytes, fingerprint: str) -> str | None:
    """The bank key, or None when this code doesn't open this copy (or the copy was tampered with)."""
    try:
        value = json.loads(blob)
        salt, iv, ct = (_unb64(value[k], 4096) for k in ("salt", "iv", "ct"))
        if value.get("v") != 1 or len(salt) != 32 or len(iv) != 12:
            return None
        return AESGCM(_key(owner, salt)).decrypt(iv, ct, AAD.format(fingerprint=fingerprint).encode()).decode()
    except Exception:
        return None


def row(db) -> dict | None:
    """The recovery code copy, with a hash of its wrapped key (to match the helper's own record)."""
    try:
        got = db.execute("SELECT fingerprint, created_at, blob FROM key_copies WHERE id=? AND kind=?", (ID, ID)).fetchone()
    except Exception:
        return None
    if not got:
        return None
    return {"fingerprint": got[0], "at": got[1], "blob": str(got[2]), "hash": hashlib.sha256(str(got[2]).encode()).hexdigest()}


def save(db, fingerprint: str, blob: str, at: str) -> None:
    db.execute("""INSERT INTO key_copies(id, kind, fingerprint, blob, created_at) VALUES(?,?,?,?,?)
                  ON CONFLICT(id) DO UPDATE SET kind=excluded.kind, fingerprint=excluded.fingerprint, blob=excluded.blob,
                  created_at=excluded.created_at""", (ID, ID, fingerprint, blob, at))
    db.commit()


def drop_others(db) -> None:
    """Removes any other kind of copy (an earlier build also saved Face ID copies; nothing reads them now)."""
    db.execute("DELETE FROM key_copies WHERE id<>? OR kind<>?", (ID, ID))
    db.commit()
