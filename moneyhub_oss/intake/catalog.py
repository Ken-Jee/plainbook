from __future__ import annotations

import hashlib
import io
import os
import re
import sqlite3
import stat
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from .. import hubdb
from ..sizes import size_text

ARCHIVE_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)

MIME = {
    ".csv": "text/csv",
    ".ofx": "application/x-ofx",
    ".qfx": "application/x-qfx",
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".heic": "image/heic",
    ".zip": "application/zip",
    ".txt": "text/plain",
}
PDF_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
SHA_RE = re.compile(r"[0-9a-f]{64}")
WIN_ABS = re.compile(r"^[A-Za-z]:[\\/]")


class IntakeError(Exception):
    pass


class UnsupportedFile(IntakeError):
    pass


class LimitExceeded(IntakeError):
    pass


class UnsafeArchive(IntakeError):
    pass


@dataclass(frozen=True)
class Limits:
    max_bytes: int = 25 * 1024 * 1024
    max_pdf_pages: int = 500
    max_zip_entries: int = 500
    max_zip_bytes: int = 100 * 1024 * 1024
    max_ratio: float = 100.0

    @classmethod
    def from_config(cls, cfg) -> "Limits":
        mb = max(1, int(getattr(cfg, "intake_max_mb", 25)))
        return cls(max_bytes=mb * 1024 * 1024)


def secure_dir(path: Path) -> Path:
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(path, 0o700)
    return path


def _mime_for(original_name: str) -> tuple[str, str]:
    name = Path(str(original_name or "")).name.strip()
    if not name:
        raise UnsupportedFile("intake: the original name is empty")
    suffix = Path(name).suffix.lower()
    mime = MIME.get(suffix)
    if not mime:
        allowed = ", ".join(sorted(ext.lstrip(".") for ext in MIME))
        raise UnsupportedFile(f"intake: {suffix or 'no extension'} is not allowed; use one of {allowed}")
    return suffix, mime


def _read_limited(source, max_bytes: int) -> bytes:
    if isinstance(source, (bytes, bytearray, memoryview)):
        content = bytes(source)
    else:
        path = Path(source)
        if not path.is_file():
            raise UnsupportedFile("intake: the source is not a regular file")
        if path.stat().st_size > max_bytes:
            raise LimitExceeded(f"intake: the file is larger than {size_text(max_bytes)}")
        content = path.read_bytes()
    if len(content) > max_bytes:
        raise LimitExceeded(f"intake: the file is larger than {size_text(max_bytes)}")
    return content


def _check_pdf(content: bytes, limits: Limits) -> None:
    if not content.startswith(b"%PDF-"):
        raise UnsupportedFile("intake: the file is not a PDF")
    pages = len(PDF_PAGE.findall(content))
    if pages > limits.max_pdf_pages:
        raise LimitExceeded(f"intake: the PDF has {pages} pages; the limit is {limits.max_pdf_pages}")


def _zip_infos(zf: zipfile.ZipFile, limits: Limits) -> list[zipfile.ZipInfo]:
    infos = zf.infolist()
    if len(infos) > limits.max_zip_entries:
        raise LimitExceeded(f"intake: the zip has {len(infos)} entries; the limit is {limits.max_zip_entries}")
    total = 0
    for info in infos:
        name = info.filename
        if not name:
            raise UnsafeArchive("intake: the zip has an entry with no name")
        if name.startswith(("/", "\\")) or WIN_ABS.match(name):
            raise UnsafeArchive(f"intake: the zip entry {name[:80]!r} has an absolute path")
        if ".." in name.replace("\\", "/").split("/"):
            raise UnsafeArchive(f"intake: the zip entry {name[:80]!r} climbs out of the archive")
        if (info.external_attr >> 16) & 0o170000 == stat.S_IFLNK:
            raise UnsafeArchive(f"intake: the zip entry {name[:80]!r} is a symlink")
        if info.flag_bits & 0x1:
            raise UnsafeArchive(f"intake: the zip entry {name[:80]!r} is encrypted")
        if info.is_dir():
            continue
        if info.file_size > limits.max_bytes:
            raise LimitExceeded(f"intake: the zip entry {name[:80]!r} is larger than {size_text(limits.max_bytes)}")
        if info.file_size >= 1024 and (info.compress_size <= 0
                                       or info.file_size / info.compress_size > limits.max_ratio):
            raise LimitExceeded(f"intake: the zip entry {name[:80]!r} compresses more than {limits.max_ratio:g} to 1")
        total += info.file_size
    if total > limits.max_zip_bytes:
        raise LimitExceeded(f"intake: the zip expands to {total} bytes; the limit is {limits.max_zip_bytes}")
    return infos


def _check_zip(content: bytes, limits: Limits) -> None:
    if not zipfile.is_zipfile(io.BytesIO(content)):
        raise UnsupportedFile("intake: the file is not a zip archive")
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            _zip_infos(zf, limits)
    except ARCHIVE_ERRORS as e:
        raise UnsafeArchive(f"intake: the zip is malformed: {str(e)[:120]}") from None


HEIC_BRANDS = (b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1")


def image_magic(suffix: str, content: bytes) -> bool:
    if suffix == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if suffix in (".jpg", ".jpeg"):
        return content.startswith(b"\xff\xd8\xff")
    if suffix == ".heic":
        return content[4:8] == b"ftyp" and content[8:12] in HEIC_BRANDS
    return False


def _check_content(suffix: str, content: bytes, limits: Limits) -> None:
    if suffix == ".pdf":
        _check_pdf(content, limits)
    elif suffix == ".zip":
        _check_zip(content, limits)
    elif suffix in (".png", ".jpg", ".jpeg", ".heic") and not image_magic(suffix, content):
        raise UnsupportedFile("intake: the file is not the image its name says")


def extract_zip_entries(source, dest: Path, limits: Limits | None = None) -> list[tuple[str, str]]:
    limits = limits or Limits()
    content = _read_limited(source, limits.max_bytes)
    if not zipfile.is_zipfile(io.BytesIO(content)):
        raise UnsupportedFile("intake: the file is not a zip archive")
    out: list[tuple[str, str]] = []
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            infos = _zip_infos(zf, limits)
            root = secure_dir(Path(dest))
            for info in infos:
                if info.is_dir():
                    continue
                digest = hashlib.sha256()
                fd, tmp = tempfile.mkstemp(dir=str(root), prefix=".tmp-")
                try:
                    size = 0
                    with os.fdopen(fd, "wb") as fh, zf.open(info) as src:
                        while True:
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            size += len(chunk)
                            if size > limits.max_bytes:
                                raise LimitExceeded(f"intake: the zip entry {info.filename[:80]!r} is larger than "
                                                    f"{size_text(limits.max_bytes)}")
                            digest.update(chunk)
                            fh.write(chunk)
                    sha = digest.hexdigest()
                    final = root / sha
                    os.chmod(tmp, 0o600)
                    if final.exists():
                        os.unlink(tmp)
                    else:
                        os.replace(tmp, final)
                    out.append((sha, info.filename))
                except BaseException:
                    try:
                        os.unlink(tmp)
                    except FileNotFoundError:
                        pass
                    raise
    except ARCHIVE_ERRORS as e:
        raise UnsafeArchive(f"intake: the zip is malformed: {str(e)[:120]}") from None
    return out


def extract_zip(source, dest: Path, limits: Limits | None = None) -> list[str]:
    return [sha for sha, _ in extract_zip_entries(source, dest, limits)]


class Catalog:
    def __init__(self, data_dir: Path, conn: sqlite3.Connection, limits: Limits | None = None):
        self.conn = conn
        self.limits = limits or Limits()
        self.root = secure_dir(Path(data_dir) / "intake")
        self.files = secure_dir(self.root / "files")
        self.extracted = secure_dir(self.root / "extracted")

    def _store(self, sha: str, content: bytes) -> None:
        final = self.files / sha
        if final.exists():
            os.chmod(final, 0o600)
            return
        fd, tmp = tempfile.mkstemp(dir=str(self.files), prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(content)
            os.chmod(tmp, 0o600)
            os.replace(tmp, final)
        except BaseException:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
            raise

    def add(self, source, original_name: str, parent_sha: str | None = None) -> str:
        name = Path(str(original_name or "")).name.strip()[:255]
        suffix, mime = _mime_for(name)
        content = _read_limited(source, self.limits.max_bytes)
        _check_content(suffix, content, self.limits)
        sha = hashlib.sha256(content).hexdigest()
        self._store(sha, content)
        self.conn.execute(
            "INSERT OR IGNORE INTO intake_files(sha, original_name, size, mime, added_at, status, parent_sha) "
            "VALUES(?,?,?,?,?,'new',?)",
            (sha, name, len(content), mime, hubdb.now(), parent_sha))
        return sha

    def get(self, sha: str) -> Path:
        if not SHA_RE.fullmatch(sha or ""):
            raise IntakeError("intake: bad sha")
        return self.files / sha

    def entry(self, sha: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM intake_files WHERE sha=?", (sha,)).fetchone()
        return dict(row) if row else None

    def record(self, sha: str, *, parser: str | None = None, parser_version: str | None = None,
               status: str | None = None, error: str | None = None, rows: int | None = None) -> None:
        self.conn.execute(
            "UPDATE intake_files SET parser=COALESCE(?, parser), parser_version=COALESCE(?, parser_version), "
            "status=COALESCE(?, status), rows=COALESCE(?, rows), error=? WHERE sha=?",
            (parser, parser_version, status, rows, error, sha))

    def extract(self, sha: str, limits: Limits | None = None) -> list[str]:
        return extract_zip(self.get(sha), self.extracted / sha, limits or self.limits)

    def extract_entries(self, sha: str, limits: Limits | None = None) -> list[tuple[str, str]]:
        return extract_zip_entries(self.get(sha), self.extracted / sha, limits or self.limits)
