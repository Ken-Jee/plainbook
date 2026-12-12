"""Bank files uploaded in the app. The web server only drops them in an inbox folder; the jobs worker
imports them with the intake pipeline and leaves a small result the app reads back."""
from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

from .. import heavylock
from ..hubdb import now

INBOX = "file-uploads"
PATH = "/api/files/upload"
KINDS = ("csv", "ofx", "qfx")
CHUNK = 64 * 1024
HEAD = 1024
KEEP_S = 86400
ID_RE = re.compile(r"[0-9a-f]{32}")
BINARY = (b"%PDF-", b"PK\x03\x04", b"\x89PNG", b"\xff\xd8\xff")
LAYOUT = "We couldn't tell how this CSV is laid out. Choose your bank's layout and try again."
WRONG_LAYOUT = "That layout doesn't fit this file. Try another one."
NOT_OFX = "This file couldn't be read as a bank statement. Check that it's the OFX or QFX file from your bank."
NOT_BANK = "This doesn't look like a bank statement."
LOST = "The upload didn't arrive whole. Try again."


class UploadError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def inbox(data_dir: Path) -> Path:
    return Path(data_dir) / INBOX


def kind(name: str | None) -> str | None:
    ext = Path(str(name or "")).suffix.lower().lstrip(".")
    return ext if ext in KINDS else None


def clean_name(name: str) -> str:
    base = "".join(c for c in Path(name).name if c.isprintable()).strip()
    return base[-120:]


def head_ok(ext: str, head: bytes) -> bool:
    if b"\x00" in head or head.startswith(BINARY):
        return False
    return ext == "csv" or b"OFX" in head.upper()


def _write_json(path: Path, payload: dict) -> None:
    part = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(payload))
    os.replace(part, path)


def receive(rfile, length: int, name: str, preset: str | None, data_dir: Path, *, account: str | None = None) -> str:
    ext = kind(name)
    d = inbox(data_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    rid = secrets.token_hex(16)
    tmp = d / f"{rid}.part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    got, head = 0, b""
    try:
        with os.fdopen(fd, "wb") as fh:
            while got < length:
                chunk = rfile.read(min(CHUNK, length - got))
                if not chunk:
                    raise UploadError(400, "upload cut short")
                if len(head) < HEAD:
                    head += chunk[:HEAD - len(head)]
                    if (len(head) >= HEAD or got + len(chunk) >= length) and not head_ok(ext, head):
                        raise UploadError(415, "the file is not the type it says")
                got += len(chunk)
                fh.write(chunk)
        with heavylock.hold(data_dir):
            os.replace(tmp, d / f"{rid}.upload")
            _write_json(d / f"{rid}.request.json", {"name": clean_name(name), "preset": preset, "account": account})
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return rid


WORKER_S = 90


def worker_running(data_dir: Path, now_s: float | None = None) -> bool:
    """True when the jobs worker (`plainbook schedule`) ran its uploads job lately."""
    from datetime import datetime
    try:
        at = json.loads((Path(data_dir) / "schedule.json").read_text())["jobs"]["uploads"]["at"]
        last = datetime.fromisoformat(at).timestamp()
    except (OSError, ValueError, TypeError, KeyError):
        return False
    return abs((time.time() if now_s is None else now_s) - last) <= WORKER_S


def status(data_dir: Path, rid: str | None) -> dict | None:
    if not rid or not ID_RE.fullmatch(rid):
        return None
    d = inbox(data_dir)
    try:
        return json.loads((d / f"{rid}.result.json").read_text())
    except (FileNotFoundError, ValueError):
        pass
    if not (d / f"{rid}.request.json").exists():
        return None
    return {"id": rid, "state": "queued", "worker": worker_running(data_dir)}


def _detail(message: str | None) -> str:
    text = str(message or "")
    head, sep, rest = text.partition(": ")
    if sep and re.fullmatch(r"[A-Za-z]+", head):
        text = rest
    for prefix in ("file: ", "intake: "):
        text = text.removeprefix(prefix)
    return f"This file couldn't be imported: {text.rstrip('.')}." if text else "This file couldn't be imported."


def result(rid: str, name: str, preset: str | None, got: dict | None, error: str | None, presets: list[str]) -> dict:
    out = {"id": rid, "name": name, "state": "done", "status": "failed", "added": 0, "modified": 0, "skipped": 0, "accounts": 0,
           "transactions": 0, "error": None, "presets": [], "finished_at": now()}
    if got is None:
        out["error"] = error
        return out
    if got["status"] == "loaded":
        if got["duplicate"]:
            out["status"] = "duplicate"
            return out
        out.update(status="loaded", added=got["added"], modified=got["modified"],
                   skipped=got["transactions"] - got["added"] - got["modified"],
                   transactions=got["transactions"], accounts=got["accounts"], new_account=got.get("new_account"))
        return out
    csv = kind(name) == "csv"
    if csv and (got["status"] == "unsupported" or got["status"] == "failed" and not got["transactions"]):
        out.update(error=WRONG_LAYOUT if preset else LAYOUT, presets=presets)
    elif got["status"] == "unsupported":
        out["error"] = NOT_OFX
    elif got["status"] == "failed":
        out["error"] = _detail(error)
    else:
        out["error"] = NOT_BANK
    return out


def _read(path: Path, limit: int) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(limit + 1)
    return data if len(data) <= limit else None


def pending(data_dir: Path) -> list[str]:
    d = inbox(data_dir)
    if not d.is_dir():
        return []
    return sorted(p.name.removesuffix(".request.json") for p in d.iterdir()
                  if p.name.endswith(".request.json") and ID_RE.fullmatch(p.name.removesuffix(".request.json")))


def prune(data_dir: Path, now_s: float | None = None) -> None:
    d = inbox(data_dir)
    if not d.is_dir():
        return
    cutoff = (time.time() if now_s is None else now_s) - KEEP_S
    for p in d.iterdir():
        if p.name.endswith(".request.json"):
            continue
        try:
            if p.lstat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass


def run(cfg) -> dict:
    """The jobs worker's `uploads` job: import every waiting upload, then forget old results."""
    from contextlib import nullcontext
    from types import SimpleNamespace
    from .. import hubdb, plugins as pluginmod
    from ..sources import presets
    from . import catalog, pipeline
    ids = pending(cfg.data_dir)
    if ids:
        d = inbox(cfg.data_dir)
        limit = catalog.Limits.from_config(cfg).max_bytes
        names = [p.name for p in presets.PRESETS]
        conn = hubdb.open_hub(cfg.hub_db)
        hub = SimpleNamespace(cfg=cfg, hub=conn, plugins=pluginmod.load(cfg.plugins), lock=nullcontext(),
                              _bump=lambda: None)
        try:
            with heavylock.hold(cfg.data_dir):
                for rid in ids:
                    request = d / f"{rid}.request.json"
                    if not request.exists():
                        continue
                    try:
                        ask = json.loads(request.read_text())
                    except (OSError, ValueError):
                        ask = {}
                    name = str(ask.get("name") or "")
                    account = ask.get("account") or None
                    preset = ask.get("preset") or None
                    data = _read(d / f"{rid}.upload", limit) if kind(name) else None
                    got, error = None, LOST
                    if data is not None:
                        cat = catalog.Catalog(cfg.data_dir, conn, catalog.Limits.from_config(cfg))
                        try:
                            got = pipeline.ingest(hub, data, name=name, preset=preset, account=account)
                            if got["duplicate"] and got["status"] != "loaded":
                                got = pipeline.retry(hub, got["sha"], preset=preset, account=account)
                            error = (cat.entry(got["sha"]) or {}).get("error")
                        except Exception as e:
                            got, error = None, _detail(str(e) if isinstance(e, catalog.IntakeError) else None)
                    _write_json(d / f"{rid}.result.json", result(rid, name, preset, got, error, names))
                    (d / f"{rid}.upload").unlink(missing_ok=True)
                    request.unlink(missing_ok=True)
        finally:
            conn.close()
    with heavylock.hold(cfg.data_dir):
        prune(cfg.data_dir)
    return {"files": len(ids)}
