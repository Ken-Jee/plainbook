"""The owner's proof for the bank key's recovery code (platform::pairing is the twin).

The web process relays every request to the sync helper, so a sealed request alone isn't the owner's word: anything
that can write the data folder's `link/` can seal one too. So the first recovery code, or a new one when the current
one is lost, needs a **pairing code** the helper printed to its own log (once, short-lived, only its hash on disk).

The helper also keeps a record, in its own folder (`MONEYHUB_SYNC_STATE_DIR`, outside the data volume), of the
recovery code copy it made: a hash of it, as a JSON body plus an HMAC of it under the bank key. That record, never the
bank data, says whether a code exists, and a restore must bring back the key it was written under."""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from pathlib import Path

from . import crypto

FILE = "pairing.json"
CODE_FILE = "pairing-code.json"
CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
CODE_LEN = 12
CODE_TTL_S = 900
NEEDED = "pairing needed"  # the page asks for the pairing code when it sees this error
EXPIRED = "That pairing code has expired. A new one is in the sync helper's log."
WRONG_CODE = "That pairing code isn't right. Check the sync helper's log."
_ASCII = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


class PairingError(Exception):
    pass


def normalize(code) -> str:
    """ASCII letters and digits only, upper-cased: anything else (spaces, dashes, look-alike Unicode) is dropped."""
    return "".join(c for c in code if c in _ASCII).upper() if isinstance(code, str) else ""


def _digest(code: str) -> str:
    return hashlib.sha256(f"plainbook pairing code v1:{normalize(code)}".encode()).hexdigest()


def _write(path: Path, payload: dict) -> None:
    from .setup import _write as write
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write(path, payload)


def _read(path: Path) -> dict | None:
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def make_code(folder: Path | None = None) -> str:
    """A fresh pairing code, replacing any earlier one, grouped XXXX-XXXX-XXXX for the helper's log."""
    folder = folder or crypto.state_dir()
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
    _write(folder / CODE_FILE, {"sha256": _digest(code), "made_at": time.time()})
    return "-".join(code[i:i + 4] for i in range(0, CODE_LEN, 4))


def banner(code: str) -> str:
    return (f"setup: pairing code {code} (type it in the app to save a recovery code for the bank key; it works once, "
            f"for {CODE_TTL_S // 60} minutes)")


def take_code(code, folder: Path | None = None) -> None:
    """Checks the pairing code; raises PairingError, printing a new code when it was missing or expired, so the
    owner always finds a fresh one in the log. The caller clears it once the request has succeeded."""
    folder = folder or crypto.state_dir()
    saved = _read(folder / CODE_FILE) or {}
    made = saved.get("made_at")
    fresh = isinstance(made, (int, float)) and 0 <= time.time() - made < CODE_TTL_S
    if not fresh:
        print(banner(make_code(folder)), flush=True)
        raise PairingError(EXPIRED if normalize(code) else NEEDED)
    if not normalize(code):
        raise PairingError(NEEDED)
    want = saved.get("sha256") if isinstance(saved.get("sha256"), str) else ""
    if len(normalize(code)) != CODE_LEN or not hmac.compare_digest(want, _digest(code)):
        raise PairingError(WRONG_CODE)


def clear_code(folder: Path | None = None) -> None:
    ((folder or crypto.state_dir()) / CODE_FILE).unlink(missing_ok=True)


class Record:
    """The helper's record of its recovery code copy: `code` is a hash of the copy it made, or None. `trusted` is
    False until its HMAC checks out under the bank key in use."""

    def __init__(self, code: str | None, trusted: bool):
        self.code = code
        self.trusted = trusted


def proof(proof_key: bytes, body: str) -> str:
    return hmac.new(proof_key, f"pairing:{body}".encode(), hashlib.sha256).hexdigest()


def load(proof_key: bytes | None, folder: Path | None = None) -> Record | None:
    """The record, or None when there is none. With no bank key (restoring), it is returned untrusted."""
    got = _read((folder or crypto.state_dir()) / FILE)
    if not got or not isinstance(got.get("body"), str):
        return None
    try:
        body = json.loads(got["body"])
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    code = body.get("code") if isinstance(body.get("code"), str) else None
    ok = bool(proof_key) and isinstance(got.get("proof"), str) and hmac.compare_digest(proof(proof_key, got["body"]), got["proof"])
    return Record(code, ok)


def store(proof_key: bytes, code: str, folder: Path | None = None) -> None:
    body = json.dumps({"v": 2, "code": code}, sort_keys=True)
    _write((folder or crypto.state_dir()) / FILE, {"body": body, "proof": proof(proof_key, body)})


def blob_hash(blob: str) -> str:
    return hashlib.sha256(blob.encode()).hexdigest()
