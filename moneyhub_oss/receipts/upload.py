from __future__ import annotations

import hashlib
import os
import secrets
from pathlib import Path

from .store import inbox_dir

MAX_BYTES = 15 * 1024 * 1024
CHUNK = 64 * 1024
TYPES = {"image/jpeg": "jpg", "image/png": "png", "image/heic": "heic", "application/pdf": "pdf"}
HEIC_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}


class UploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def magic_ok(mime: str, head: bytes) -> bool:
    if mime == "image/jpeg":
        return head[:3] == b"\xff\xd8\xff"
    if mime == "image/png":
        return head[:8] == b"\x89PNG\r\n\x1a\n"
    if mime == "application/pdf":
        return head[:5] == b"%PDF-"
    if mime == "image/heic":
        return head[4:8] == b"ftyp" and head[8:12] in HEIC_BRANDS
    return False


def ensure_inbox(data_dir: Path) -> Path:
    d = inbox_dir(data_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    return d


def receive(rfile, length: int, mime: str, data_dir: Path) -> tuple[str, str]:
    d = ensure_inbox(data_dir)
    rid = secrets.token_hex(16)
    tmp = d / f"{rid}.part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    h = hashlib.sha256()
    got = 0
    head = b""
    try:
        with os.fdopen(fd, "wb") as fh:
            while got < length:
                chunk = rfile.read(min(CHUNK, length - got))
                if not chunk:
                    raise UploadError(400, "upload cut short")
                if len(head) < 12:
                    head += chunk[:12 - len(head)]
                    if len(head) >= 12 or got + len(chunk) >= length:
                        if not magic_ok(mime, head):
                            raise UploadError(415, "the file is not the type it says")
                got += len(chunk)
                h.update(chunk)
                fh.write(chunk)
        if not magic_ok(mime, head):
            raise UploadError(415, "the file is not the type it says")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp.name, h.hexdigest()


def finalize(data_dir: Path, tmp_name: str, mime: str) -> str:
    d = inbox_dir(data_dir)
    final = tmp_name.removesuffix(".part") + "." + TYPES[mime]
    os.replace(d / tmp_name, d / final)
    return final


def discard(data_dir: Path, name: str | None) -> None:
    if name and "/" not in name and not name.startswith("."):
        (inbox_dir(data_dir) / name).unlink(missing_ok=True)
