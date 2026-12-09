from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path

FORMAT = 1
MANIFEST = "manifest.json"
STORES = ("hub.sqlite", "bank.sqlite")
FILES = ("bill-statements.jsonl",)
DIRS = ("receipts", "receipts-inbox", "intake", "logos")
CHUNK = 1024 * 1024


class BackupError(Exception):
    pass


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def _snapshot(src: Path, dst: Path) -> None:
    src_conn = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
    try:
        src_conn.execute("PRAGMA busy_timeout=5000")
        dst_conn = sqlite3.connect(dst)
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
    finally:
        src_conn.close()
    os.chmod(dst, 0o600)


def schema_version(path: Path) -> int | None:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'").fetchone():
            return None
        return conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
    finally:
        conn.close()


def create(data_dir: Path, out_dir: Path | None = None, *, with_files: bool = True,
           now: datetime | None = None) -> dict:
    data_dir = Path(data_dir)
    hub = data_dir / "hub.sqlite"
    if not hub.is_file():
        raise BackupError(f"no app store at {hub}")
    out_dir = Path(out_dir) if out_dir else data_dir / "backups"
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(out_dir, 0o700)
    tmp = Path(tempfile.mkdtemp(dir=out_dir, prefix=".backup-"))
    try:
        entries: list[dict] = []
        for name in STORES:
            src = data_dir / name
            if src.is_file():
                _snapshot(src, tmp / name)
        for name in FILES:
            src = data_dir / name
            if src.is_file():
                shutil.copyfile(src, tmp / name)
                os.chmod(tmp / name, 0o600)
        if with_files:
            for d in DIRS:
                root = data_dir / d
                if not root.is_dir():
                    continue
                for f in sorted(root.rglob("*")):
                    if f.is_file() and not f.is_symlink():
                        rel = f.relative_to(data_dir)
                        dest = tmp / rel
                        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                        shutil.copyfile(f, dest)
                        os.chmod(dest, 0o600)
        for f in sorted(tmp.rglob("*")):
            if f.is_file():
                entries.append({"name": f.relative_to(tmp).as_posix(), "bytes": f.stat().st_size, "sha256": _sha(f)})
        manifest = {"format": FORMAT, "created_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
                    "schema": schema_version(tmp / "hub.sqlite"), "files": entries}
        (tmp / MANIFEST).write_text(json.dumps(manifest, indent=1))
        os.chmod(tmp / MANIFEST, 0o600)
        archive = out_dir / f"moneyhub-{_stamp(now)}.tar.gz"
        partial = archive.with_name(archive.name + ".part")
        with tarfile.open(partial, "w:gz") as tar:
            for name in sorted([e["name"] for e in entries] + [MANIFEST]):
                tar.add(tmp / name, arcname=name, recursive=False)
        os.chmod(partial, 0o600)
        os.replace(partial, archive)
        return {"file": str(archive), "bytes": archive.stat().st_size, "files": len(entries),
                "schema": manifest["schema"], "created_at": manifest["created_at"]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _archive_time(path: Path) -> datetime | None:
    name = path.name
    if not (name.startswith("moneyhub-") and name.endswith(".tar.gz")):
        return None
    raw = name[len("moneyhub-"):-len(".tar.gz")]
    try:
        return datetime.strptime(raw, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def prune(out_dir: Path, daily: int = 7, weekly: int = 4) -> dict:
    out_dir = Path(out_dir)
    stamped = []
    for p in sorted(out_dir.glob("moneyhub-*.tar.gz")):
        when = _archive_time(p)
        if when is not None and p.is_file():
            stamped.append((when, p))
    stamped.sort(key=lambda t: (t[0], t[1].name))
    if not stamped:
        return {"kept": [], "removed": []}
    keep = {stamped[-1][1].name}
    days = sorted({w.date() for w, _ in stamped}, reverse=True)[:max(0, daily)]
    for day in days:
        keep.add(max((t for t in stamped if t[0].date() == day), key=lambda t: t[1].name)[1].name)
    weeks = sorted({(w.isocalendar()[0], w.isocalendar()[1]) for w, _ in stamped}, reverse=True)[:max(0, weekly)]
    for week in weeks:
        pick = max((t for t in stamped if (t[0].isocalendar()[0], t[0].isocalendar()[1]) == week),
                   key=lambda t: t[1].name)
        keep.add(pick[1].name)
    removed = []
    for _, p in stamped:
        if p.name not in keep:
            p.unlink()
            removed.append(str(p))
    return {"kept": sorted(keep), "removed": sorted(removed)}


def _safe_name(name: str) -> bool:
    parts = Path(name).parts
    return bool(parts) and not Path(name).is_absolute() and ".." not in parts and parts[0] in (MANIFEST, *STORES, *FILES, *DIRS)


def _read(tar: tarfile.TarFile, name: str) -> bytes:
    f = tar.extractfile(name)
    if f is None:
        raise BackupError(f"the archive has no {name}")
    return f.read()


def inspect(archive: Path) -> dict:
    try:
        with tarfile.open(archive, "r:gz") as tar:
            manifest = json.loads(_read(tar, MANIFEST))
    except (tarfile.TarError, OSError, KeyError, json.JSONDecodeError) as e:
        raise BackupError(f"not a Plainbook backup: {e}") from None
    if manifest.get("format") != FORMAT:
        raise BackupError(f"unsupported backup format {manifest.get('format')!r}")
    return manifest


def restore(archive: Path, data_dir: Path, *, force: bool = False, dry_run: bool = False) -> dict:
    archive, data_dir = Path(archive), Path(data_dir)
    manifest = inspect(archive)
    files = manifest.get("files") or []
    data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(data_dir, 0o700)
    tmp = Path(tempfile.mkdtemp(dir=data_dir, prefix=".restore-"))
    try:
        checked = 0
        with tarfile.open(archive, "r:gz") as tar:
            for entry in files:
                name = entry.get("name") or ""
                if not _safe_name(name):
                    raise BackupError(f"the archive names a path outside the data dir: {name!r}")
                member = tar.getmember(name)
                if not member.isfile():
                    raise BackupError(f"{name} is not a regular file")
                dest = tmp / name
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                h = hashlib.sha256()
                src = tar.extractfile(member)
                if src is None:
                    raise BackupError(f"{name} cannot be read")
                with open(dest, "wb") as out:
                    for chunk in iter(lambda: src.read(CHUNK), b""):
                        h.update(chunk)
                        out.write(chunk)
                os.chmod(dest, 0o600)
                if h.hexdigest() != entry.get("sha256"):
                    raise BackupError(f"{name} does not match the manifest (the archive is damaged)")
                checked += 1
        if dry_run:
            return {"ok": True, "files": checked, "schema": manifest.get("schema"), "dry_run": True}
        present = [n for n in (*STORES, *FILES, *DIRS) if (data_dir / n).exists()]
        aside = None
        if present:
            if not force:
                raise BackupError(f"{data_dir} already holds {', '.join(present)}; stop the app, then pass --force "
                                 "(the current files are moved to a pre-restore folder, never deleted)")
            aside = data_dir / f"pre-restore-{_stamp()}"
            aside.mkdir(mode=0o700)
            for f in sorted(data_dir.iterdir()):
                if f.name.startswith(".") or f == aside:
                    continue
                if f.is_dir() and f.name in DIRS:
                    os.replace(f, aside / f.name)
                elif f.is_file() and (f.name in (*STORES, *FILES, *DIRS) or f.name.endswith("-wal") or f.name.endswith("-shm")):
                    os.replace(f, aside / f.name)
        restored = 0
        for entry in files:
            rel = Path(entry["name"])
            dest = data_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.replace(tmp / rel, dest)
            restored += 1
        return {"ok": True, "files": restored, "schema": manifest.get("schema"), "moved_aside": str(aside) if aside else None}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
