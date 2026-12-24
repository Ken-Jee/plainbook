from __future__ import annotations

import os
import re
import zipfile
import zlib
from pathlib import Path

from ..sources import file_source, store as bankstore
from . import catalog, ocr, parsers
from .orders import load as orderload

DEFAULT_ACCOUNT = ""
DEFAULT_INSTITUTION = "Imported statement"
DEFAULT_CURRENCY = "USD"
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
ZIP_MIME = "application/zip"
MANUAL_OCR_MESSAGE = "OCR is off: add this receipt by hand, or enable the ocr profile"


def _load(cfg, result: parsers.ParseResult) -> dict:
    txns = list(result.rows)
    accounts = {result.account} if result.account else {t.get("account_id") for t in txns if t.get("account_id")}
    got = {"transactions": txns, "accounts": accounts, "institution": result.institution,
           "balance": result.balance, "observed_at": result.observed_at, "nickname": result.nickname}
    path = Path(cfg.bank_db)
    st = bankstore.Store(path.parent, name=path.name)
    try:
        counts, _ = file_source.load(st, got, result.currency or DEFAULT_CURRENCY,
                                     result.institution or DEFAULT_INSTITUTION)
        return {**counts, "accounts": len(accounts)}
    finally:
        st.close()


def _out(sha: str, status: str, *, name: str | None = None, parser: str | None = None,
         parser_version: str | None = None, counts: dict | None = None, transactions: int = 0,
         documents: int = 0, rows: int = 0, duplicate: bool = False, error: str | None = None,
         loaded: int = 0, synthetic: bool = False, preset: str | None = None) -> dict:
    counts = counts or {}
    return {"sha": sha, "status": status, "name": name, "parser": parser, "parser_version": parser_version,
            "preset": preset, **({"accounts": counts["accounts"]} if "accounts" in counts else {}),
            **({"new_account": counts["new_account"]} if "new_account" in counts else {}),
            "added": counts.get("added", 0), "modified": counts.get("modified", 0),
            "removed": counts.get("removed", 0), "transactions": transactions, "documents": documents,
            "rows": rows, "duplicate": duplicate, "error": error, "loaded": loaded, "synthetic": synthetic}


def _registry(hub, account: str | None, institution: str | None, currency: str | None,
              backend: ocr.OcrBackend | None = None, preset: str | None = None) -> parsers.ParserRegistry:
    return parsers.registry_for(hub.plugins, ocr=backend, account=account or DEFAULT_ACCOUNT,
                                institution=institution, currency=currency,
                                preset=preset, receipt_grammar=getattr(hub.cfg, "receipt_grammar", None))


def _needs_manual(backend: ocr.OcrBackend, cat: catalog.Catalog, sha: str, source: Path) -> bool:
    if backend.available():
        return False
    mime = (cat.entry(sha) or {}).get("mime") or ""
    if mime.startswith("image/"):
        return True
    if mime == "application/pdf":
        try:
            return not ocr.read_pdf_text(source)
        except ocr.OcrLimit:
            raise
        except ocr.OcrError:
            return True
    return False


def _ingest_file(hub, cat: catalog.Catalog, sha: str, source: Path, *, account: str | None,
                 institution: str | None, currency: str | None,
                 backend: ocr.OcrBackend, preset: str | None = None) -> dict:
    row = cat.entry(sha) or {}
    name = row.get("original_name")
    parser = _registry(hub, account, institution, currency, backend, preset).best(source)
    if parser is None:
        try:
            manual = _needs_manual(backend, cat, sha, source)
        except ocr.OcrLimit as e:
            message = f"OcrLimit: {str(e)[:240]}"
            cat.record(sha, status="failed", error=message)
            return _out(sha, "failed", name=name, error=message)
        if manual:
            cat.record(sha, status="needs_manual", error=MANUAL_OCR_MESSAGE)
            return _out(sha, "needs_manual", name=name, error=MANUAL_OCR_MESSAGE)
        cat.record(sha, status="unsupported", error="no parser matches this file")
        return _out(sha, "unsupported", name=name)
    try:
        result = parser.parse(source)
    except Exception as e:
        message = f"{type(e).__name__}: {str(e)[:240]}"
        cat.record(sha, parser=parser.name, parser_version=parser.version, status="failed", error=message)
        return _out(sha, "failed", name=name, parser=parser.name, parser_version=parser.version, error=message,
                    preset=preset)
    if result.kind in ("receipt", "bill"):
        cat.record(sha, parser=parser.name, parser_version=parser.version, status="parsed", error=None)
        return _out(sha, "parsed", name=name, parser=parser.name, parser_version=parser.version,
                    documents=len(result.rows), preset=result.preset)
    if result.kind == "order":
        rows = len(result.rows)
        try:
            loaded = orderload.load_orders(hub, result, sha)
        except Exception as e:
            message = f"{type(e).__name__}: {str(e)[:240]}"
            cat.record(sha, parser=parser.name, parser_version=parser.version, status="failed", error=message)
            return _out(sha, "failed", name=name, parser=parser.name, parser_version=parser.version, rows=rows, error=message)
        cat.record(sha, parser=parser.name, parser_version=parser.version, status="loaded",
                   rows=rows, error=None)
        return _out(sha, "loaded", name=name, parser=parser.name, parser_version=parser.version,
                    rows=rows, loaded=loaded, synthetic=bool(getattr(parser, "synthetic", False)))
    try:
        counts = _load(hub.cfg, result)
    except Exception as e:
        message = f"{type(e).__name__}: {str(e)[:240]}"
        cat.record(sha, parser=parser.name, parser_version=parser.version, status="failed", error=message)
        return _out(sha, "failed", name=name, parser=parser.name, parser_version=parser.version, error=message,
                    transactions=len(result.rows), preset=result.preset)
    cat.record(sha, parser=parser.name, parser_version=parser.version, status="loaded", error=None)
    return _out(sha, "loaded", name=name, parser=parser.name, parser_version=parser.version, counts=counts,
                transactions=len(result.rows), preset=result.preset)


def _work_name(name: str, sha: str) -> str:
    clean = SAFE_NAME.sub("_", Path(str(name or "")).name).strip()[:80]
    return clean or f"{sha[:16]}.bin"


def _work_copy(cat: catalog.Catalog, sha: str, name: str) -> Path:
    root = catalog.secure_dir(cat.root / "work")
    target = root / f"{sha[:16]}-{_work_name(name, sha)}"
    target.write_bytes(cat.get(sha).read_bytes())
    os.chmod(target, 0o600)
    return target


def _is_zip(path: Path) -> bool:
    try:
        return zipfile.is_zipfile(path)
    except (OSError, zipfile.BadZipFile, EOFError, zlib.error, NotImplementedError, RuntimeError):
        return False


def _ingest_zip(hub, cat: catalog.Catalog, sha: str, *, account: str | None, institution: str | None,
                currency: str | None, backend: ocr.OcrBackend, force: bool = False,
                preset: str | None = None) -> dict:
    entries, refused = [], []
    counts = {"added": 0, "modified": 0, "removed": 0}
    transactions = 0
    for entry_sha, entry_name in cat.extract_entries(sha):
        source = cat.extracted / sha / entry_sha
        try:
            child = cat.add(source, entry_name, parent_sha=sha)
        except catalog.IntakeError as e:
            refused.append(str(e))
            continue
        if _is_zip(cat.get(child)):
            cat.record(child, status="failed", error="a nested zip is refused")
            refused.append(f"intake: the entry {Path(str(entry_name)).name[:80]!r} is a nested zip")
            entries.append(_out(child, "failed", name=entry_name, error="a nested zip is refused"))
            continue
        row = cat.entry(child) or {}
        if not force and row.get("status") and row["status"] != "new":
            entries.append(_out(child, row["status"], name=entry_name, parser=row.get("parser"),
                                parser_version=row.get("parser_version"), duplicate=True,
                                error=row.get("error")))
            continue
        work = _work_copy(cat, child, entry_name)
        try:
            got = _ingest_file(hub, cat, child, work, account=account, institution=institution,
                               currency=currency, backend=backend, preset=preset)
        finally:
            work.unlink(missing_ok=True)
        entries.append(got)
        counts["added"] += got["added"]
        counts["modified"] += got["modified"]
        counts["removed"] += got["removed"]
        transactions += got["transactions"]
    statuses = {e["status"] for e in entries}
    status = "loaded" if "loaded" in statuses else ("failed" if "failed" in statuses else (
        "parsed" if "parsed" in statuses else ("needs_manual" if "needs_manual" in statuses else "unsupported")))
    # a zip that did not load says which file in it stopped it, and why
    why = next((f"{e['name']}: {e['error']}" for e in entries if e["status"] == status and e.get("error")), None) \
        if status in ("failed", "needs_manual") else None
    cat.record(sha, status=status, error=why)
    row = cat.entry(sha) or {}
    out = _out(sha, status, name=row.get("original_name"), counts=counts, transactions=transactions, error=why)
    out["entries"] = entries
    out["refused"] = refused
    return out


def ingest(hub, path, *, name: str | None = None, account: str | None = None,
           institution: str | None = None, currency: str | None = None,
           ocr_backend: ocr.OcrBackend | None = None, preset: str | None = None) -> dict:
    cfg = hub.cfg
    cat = catalog.Catalog(cfg.data_dir, hub.hub, catalog.Limits.from_config(cfg))
    backend = ocr_backend or ocr.backend_from_env()
    if isinstance(path, (bytes, bytearray, memoryview)):
        if not name:
            raise catalog.IntakeError("intake: a byte source needs a name")
        source = bytes(path)
        label = name
    else:
        path = Path(path)
        source = path
        label = name or path.name
    sha = cat.add(source, label)
    entry = cat.entry(sha) or {}
    if entry.get("status") and entry.get("status") != "new":
        return _out(sha, entry["status"], name=entry.get("original_name"), parser=entry.get("parser"),
                    parser_version=entry.get("parser_version"), rows=int(entry.get("rows") or 0),
                    duplicate=True, error=entry.get("error"))
    if entry.get("mime") == ZIP_MIME:
        return _ingest_zip(hub, cat, sha, account=account, institution=institution, currency=currency,
                           backend=backend, preset=preset)
    work = _work_copy(cat, sha, entry.get("original_name") or label)
    try:
        return _ingest_file(hub, cat, sha, work, account=account, institution=institution, currency=currency,
                            backend=backend, preset=preset)
    finally:
        work.unlink(missing_ok=True)


def retry(hub, sha: str, *, account: str | None = None, institution: str | None = None,
          currency: str | None = None, ocr_backend: ocr.OcrBackend | None = None,
          preset: str | None = None) -> dict:
    cfg = hub.cfg
    cat = catalog.Catalog(cfg.data_dir, hub.hub, catalog.Limits.from_config(cfg))
    backend = ocr_backend or ocr.backend_from_env()
    row = cat.entry(sha)
    if not row:
        raise catalog.IntakeError(f"intake: no catalogued file has the sha {str(sha)[:16]!r}")
    if row.get("status") == "loaded":
        return _out(sha, "loaded", name=row.get("original_name"), parser=row.get("parser"),
                    parser_version=row.get("parser_version"), duplicate=True)
    if row.get("mime") == ZIP_MIME:
        return _ingest_zip(hub, cat, sha, account=account, institution=institution, currency=currency,
                           backend=backend, force=True, preset=preset)
    work = _work_copy(cat, sha, row.get("original_name"))
    try:
        return _ingest_file(hub, cat, sha, work, account=account, institution=institution,
                            currency=currency, backend=backend, preset=preset)
    finally:
        work.unlink(missing_ok=True)
