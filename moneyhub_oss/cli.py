from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

from .sizes import size_text

SYNC_STATE = "sync-schedule.json"


def _folders_cmd(hub, a, period) -> int:
    from . import folders
    from .api import ApiError
    if a.cmd == "folders":
        r = hub.folders_list({})
        if a.json:
            print(json.dumps(r))
        else:
            for f in r["folders"]:
                print(f"{f['slug']}\t{f['name']}\t{f['month_spend_cents'] / 100:.2f}")
        return 0
    d = hub.data()
    if a.folder is not None:
        live = hub._folders(d, folders.VIEWER)
        hit, cands = folders.resolve(a.folder, [(f["slug"], f["name"]) for f in live])
        kind, info = "folder", [{"slug": f["slug"], "name": f["name"]} for f in live if f["slug"] in cands]
    elif a.category is not None:
        tax = d["tax"]
        nodes = [nid for nid in tax.walk() if tax.active(nid)]
        hit, cands = folders.resolve(a.category, [(nid, tax.label(nid)) for nid in nodes])
        kind, info = "category", [{"id": c, "label": tax.label(c), "path": tax.path(c)} for c in cands]
    else:
        hit, kind, info = None, "all", []
    if kind != "all" and hit is None:
        print(json.dumps({"candidates": info, "error": "not one exact match; pick one of the candidates" if info else "nothing matches"}))
        return 3
    try:
        r = hub.spend_report(kind, hit, *period)
    except ApiError as e:
        print(json.dumps({"error": e.message}))
        return 1
    if a.json:
        print(json.dumps(r))
    else:
        print(f"{r['scope']['name']} {r['from']}..{r['to']}: {r['spend_cents'] / 100:.2f} over {r['count']} charges ({r['basis']})")
    return 0


def _link_cmd(cfg, a) -> int:
    import signal
    from .config import check_private_dir
    from .sources import linkjob
    check_private_dir(cfg.data_dir)

    def on_term(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_term)
    worker = linkjob.LinkWorker(cfg, page_mode=a.page, page_bind=a.bind or cfg.bind, page_port=a.port or 0,
                                on_ready=lambda url: print(f"link: open {url} on a device on the same network", flush=True))
    if not a.watch:
        handled = worker.once()
        print("link " + json.dumps({"handled": handled}))
        return 0
    while True:
        if worker.once() is None:
            time.sleep(2)


def _bank_key_cmd(a) -> int:
    from .sources import crypto
    if a.show:
        try:
            key = crypto.load_key()
        except crypto.TokenError as e:
            print(f"STOP: {e}")
            return 1
        if not key:
            print("STOP: no bank key yet; start `plainbook sync --watch` once to make one")
            return 1
        print(f"{key}\nfingerprint {crypto.TokenCipher.fingerprint(key)}; keep this copy somewhere safe, away from your backups")
        return 0
    if not a.out:
        print("STOP: --out or --show is required")
        return 2
    path = Path(a.out)
    try:
        key = crypto.write_new(path)
    except FileExistsError:
        print(f"STOP: {path} exists already (refusing to replace a bank key)")
        return 1
    print(f"bank key written to {path} (fingerprint {crypto.TokenCipher.fingerprint(key)}); mount it as a secret into the sync "
          "process only, as MONEYHUB_BANK_KEY_FILE")
    return 0


def _bank_token_cmd(cfg, a) -> int:
    import getpass
    import sys
    from .config import check_private_dir
    from .sources import crypto, store as bankstore
    check_private_dir(cfg.data_dir)
    raw = getpass.getpass("") if sys.stdin.isatty() else sys.stdin.readline().strip()
    if not raw:
        print("STOP: give the token on stdin (it is never echoed back)")
        return 1
    try:
        cipher = crypto.from_secrets()
    except crypto.TokenKeyMissing as e:
        print(f"STOP: {e}")
        return 1
    path = Path(cfg.bank_db)
    st = bankstore.Store(path.parent, name=path.name)
    try:
        row = st.db.execute("SELECT env, institution_name FROM items WHERE item_id=?", (a.item,)).fetchone()
        if row:
            if row[0] != a.env:
                print(f"STOP: item {a.item} is already in the {row[0]} env; pass --env {row[0]}")
                return 1
            st.db.execute("UPDATE items SET token_item=? WHERE item_id=?", (cipher.encrypt(raw), a.item))
        else:
            st.upsert_item(a.item, a.env, cipher.encrypt(raw), None, a.institution_name, None, None, None)
    finally:
        st.close()
    print(f"item {a.item}: credential encrypted in the bank store (env {a.env})")
    return 0


def _import_cmd(cfg, a) -> int:
    from . import sources
    from .config import check_private_dir
    from .sources import file_source, presets
    check_private_dir(cfg.data_dir)
    try:
        mapping = json.loads(a.mapping) if a.mapping else None
    except ValueError:
        print("STOP: --map must be a JSON object of CSV columns")
        return 1
    src = file_source.FileSource(path=a.path, fmt=a.format, mapping=mapping, account=a.account,
                                 institution=a.name, currency=a.currency, preset=a.preset)
    try:
        used = src.settings()["preset"]
        counts = src.sync(cfg)
    except (file_source.SourceError, sources.SourceNotConfigured) as e:
        print(f"STOP: {e}")
        return 1
    note = f" preset={used} {presets.UNVERIFIED_NOTE}" if used else ""
    print("import " + json.dumps(counts) + note)
    return 0


def _watch_archive(inbox: Path, path: Path) -> Path:
    import os
    folder = inbox / ".processed"
    if folder.is_symlink():
        raise OSError("processed folder is a symlink")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = folder / path.name
    index = 1
    while target.exists():
        target = folder / f"{path.name}.{index}"
        index += 1
    os.replace(path, target)
    return target


def _watch_read(path, limit, seen):
    import os
    import stat
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        key = (path.name, info.st_mtime_ns, info.st_size)
        if key in seen:
            return None
        chunks, total = [], 0
        while total < limit:
            chunk = os.read(fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        content = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    return info, key, content


def _watch_once(cfg, a, inbox: Path, seen: set) -> None:
    import stat
    from types import SimpleNamespace
    from . import hubdb, plugins as pluginmod
    from .intake import catalog, pipeline
    limit = catalog.Limits.from_config(cfg).max_bytes + 1
    for path in sorted(inbox.iterdir()):
        if path.name.startswith("."):
            continue
        observed = _watch_read(path, limit, seen)
        if observed is None:
            continue
        info, key, content = observed
        seen.add(key)
        conn = hubdb.open_hub(cfg.hub_db)
        hub = SimpleNamespace(cfg=cfg, hub=conn, plugins=pluginmod.load(cfg.plugins))
        try:
            got = pipeline.ingest(hub, content, name=path.name, account=a.account, institution=a.institution,
                                  currency=a.currency, preset=getattr(a, "preset", None))
        except Exception as e:
            print(f"intake: {path.name} failed: {type(e).__name__}: {str(e)[:240]}")
            continue
        finally:
            conn.close()
        print(f"intake: {path.name} {got['status']}")
        if got["status"] != "failed":
            try:
                current = path.lstat()
                if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (
                        info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size):
                    raise OSError("input changed after it was read")
                _watch_archive(inbox, path)
            except OSError as e:
                print(f"intake: {path.name} was loaded but could not be moved: {e.strerror or str(e)}")


def _intake_watch(cfg, a) -> int:
    from .config import check_private_dir
    check_private_dir(cfg.data_dir)
    inbox = Path(a.watch)
    inbox.mkdir(parents=True, exist_ok=True, mode=0o700)
    seen = set()
    try:
        while True:
            _watch_once(cfg, a, inbox, seen)
            time.sleep(5)
    except KeyboardInterrupt:
        return 0


def _intake_cmd(cfg, a) -> int:
    from contextlib import nullcontext
    from types import SimpleNamespace
    from . import hubdb, plugins as pluginmod
    from .config import check_private_dir
    from .intake import catalog, pipeline
    from .sources import presets
    check_private_dir(cfg.data_dir)
    if getattr(a, "watch", None):
        return _intake_watch(cfg, a)
    if not a.files and not a.retry:
        print("STOP: intake needs FILE... or --retry SHA")
        return 1
    conn = hubdb.open_hub(cfg.hub_db)
    hub = SimpleNamespace(cfg=cfg, hub=conn, plugins=pluginmod.load(cfg.plugins), lock=nullcontext(),
                          _bump=lambda: None)
    results, refused = [], []
    try:
        if a.retry:
            try:
                results.append(pipeline.retry(hub, a.retry, account=a.account, institution=a.institution,
                                              currency=a.currency, preset=a.preset))
            except catalog.IntakeError as e:
                refused.append(str(e))
        for name in a.files:
            try:
                if not Path(name).exists():
                    raise catalog.IntakeError("No such file or directory")
                results.append(pipeline.ingest(hub, Path(name), account=a.account, institution=a.institution,
                                               currency=a.currency, preset=a.preset))
            except catalog.IntakeError as e:
                refused.append(f"{name}: {str(e).removeprefix('intake: ')}")
    finally:
        conn.close()
    for r in results:
        refused.extend(r.get("refused") or [])
    counts = {k: sum(1 for r in results if r["status"] == k)
              for k in ("loaded", "parsed", "unsupported", "failed", "needs_manual")}
    entries = sum(len(r.get("entries") or []) for r in results)
    print(f"intake: files={len(a.files)} entries={entries} loaded={counts['loaded']} parsed={counts['parsed']} "
          f"unsupported={counts['unsupported']} "
          f"failed={counts['failed']} needs_manual={counts['needs_manual']} refused={len(refused)} "
          f"added={sum(r['added'] for r in results)} "
          f"transactions={sum(r['transactions'] for r in results)} rows={sum(r['rows'] for r in results)} "
          f"already={sum(1 for r in results if r['duplicate'])}")
    for r in results:
        if r["status"] == "parsed":
            print(f"intake: {r.get('name') or r['sha'][:16]} parsed: documents={r.get('documents', 0)} "
                  f"parser={r.get('parser')}")
    for r in results:
        if r.get("preset"):
            print(f"intake: {r.get('name') or r['sha'][:16]} preset={r['preset']} {presets.UNVERIFIED_NOTE}")
        if r["status"] == "loaded" and r.get("parser"):
            tag = " (synthetic layout)" if r.get("synthetic") else ""
            print(f"intake: {r.get('name') or r['sha'][:16]} loaded: parser={r.get('parser')}{tag}")
    for r in results:
        if r["status"] == "needs_manual":
            print(f"intake: {r.get('name') or r['sha'][:16]} needs_manual: {r.get('error')}")
    for r in results:
        if r["status"] in ("failed", "unsupported"):
            why = "no layout Plainbook knows fits this file" if r["status"] == "unsupported" else r.get("error") or "no reason was kept"
            print(f"intake: {r.get('name') or r['sha'][:16]} {r['status']}: {why}")
    for message in refused:
        print(f"STOP: {message}", file=sys.stderr)
    return 1 if refused or counts["failed"] else 0


def _sync_run(cfg, only: str | None = None) -> tuple[dict, bool]:
    import sqlite3
    from . import heavylock, hubdb, sources, statements, syncer
    from .receipts import match
    from .source import connect_ro
    conn = hubdb.open_hub(cfg.hub_db)
    try:
        everything = sources.active(cfg)
        if not everything:
            try:
                bank = connect_ro(cfg.bank_db)
                bank.execute("SELECT count(*) FROM sqlite_master")
                bank.close()
            except sqlite3.Error as e:
                raise RuntimeError(f"the bank data can't be read ({e})") from None
        names = [only] if only else everything
        source = None if not names else sources.get(names[0]) if len(names) == 1 else sources.Several(names)
        syncer.publish_source(conn, "+".join(everything) or None)

        def match_receipts() -> dict:
            return match.run_job(conn, cfg.bank_db)

        def import_statements() -> dict:
            return statements.import_file(conn, cfg.statements)
        with heavylock.hold(cfg.data_dir):
            res = syncer.run(conn, cfg.data_dir, source, cfg, receipts=match_receipts, statements=import_statements,
                             forced=bool(only))
    finally:
        conn.close()
    return res, source is not None


def _sync_once(cfg, only: str | None = None) -> int:
    from . import syncer
    res, have_source = _sync_run(cfg, only)
    if not have_source:
        print(f"sync: {syncer.NO_SOURCE}")
    print("sync " + json.dumps({k: v for k, v in res.items() if k != "error"} | {"error": bool(res.get("error"))}))
    return 0 if res["state"] in ("done", "skipped") and have_source else 1


def _sync_job(cfg, only: str | None = None) -> dict:
    res, have_source = _sync_run(cfg, only)
    if not have_source:
        return {"state": "skipped"}
    return {"state": "ok" if res["state"] in ("done", "skipped") else "failed", "error": res.get("error"),
            **{k: res[k] for k in ("added", "modified", "removed") if k in res}}


def _push_job(cfg) -> dict:
    from datetime import datetime
    from . import notify, trials
    from .api import Hub
    from .secretstore import default_store
    secrets = default_store()
    hub = Hub(cfg)
    try:
        res = notify.run(hub, key=secrets.get("MONEYHUB_VAPID_KEY"), subject=secrets.get("MONEYHUB_PUSH_SUB"), phase="all")
        told = trials.week_before(cfg, hub.hub, datetime.now())
    finally:
        hub.close()
    res["failed"] += told.get("failed", 0)
    return {**{k: res[k] for k in ("sent", "held", "failed", "due", "status") if k in res}, **({"trials": told["sent"]} if told.get("sent") else {})}


def _receipts_job(cfg) -> dict:
    from . import heavylock
    from .receipts import categorize, match, store as rstore
    conn = rstore.open_store(cfg.hub_db)
    try:
        with heavylock.hold(cfg.data_dir):
            cat = categorize.run_all(conn, cfg.bank_db)
            got = match.run_job(conn, cfg.bank_db)
    finally:
        conn.close()
    return {"receipts": cat.get("receipts_changed", 0), "lines": cat.get("lines_changed", 0),
            "matched": sum(v for v in got.values() if isinstance(v, int))}


def _backup_job(cfg) -> dict:
    from . import backup
    made = backup.create(cfg.data_dir, cfg.data_dir / "backups")
    kept = backup.prune(cfg.data_dir / "backups")
    return {"bytes": made["bytes"], "kept": len(kept["kept"]), "removed": len(kept["removed"])}


def _audit_job(cfg) -> dict:
    from .agents import audit
    from .api import Hub
    hub = Hub(cfg)
    try:
        pruned = audit.prune(hub.hub, cfg.agent_audit_days)
        return {"pruned": pruned, "chain": True}
    finally:
        hub.close()


def _uploads_job(cfg) -> dict:
    from .intake import uploads
    return uploads.run(cfg)


def _sched_jobs(cfg, names: list[str], every: int | None = None) -> list:
    from . import scheduler
    known = {"sync": (14400 if cfg.bank_source == "simplefin" else 1800, lambda: _sync_job(cfg)), "push": (300, lambda: _push_job(cfg)),
             "receipts": (1800, lambda: _receipts_job(cfg)), "backup": (86400, lambda: _backup_job(cfg)),
             "audit": (86400, lambda: _audit_job(cfg)), "uploads": (5, lambda: _uploads_job(cfg))}
    jobs = []
    for name in names:
        if name not in known:
            raise ValueError(f"unknown job {name!r}: use sync, push, receipts, backup, audit or uploads")
        interval, run = known[name]
        if name == "sync" and not cfg.bank_source:
            continue
        if name == "receipts" and not cfg.receipts:
            continue
        jobs.append(scheduler.Job(name, every or interval, run))
    return jobs


def _schedule_cmd(cfg, a) -> int:
    from . import scheduler
    from .config import check_private_dir
    check_private_dir(cfg.data_dir)
    try:
        jobs = _sched_jobs(cfg, [n.strip() for n in a.jobs.split(",") if n.strip()], every=a.interval)
    except ValueError as e:
        print(f"STOP: {e}")
        return 1
    if a.once or a.dry_run:
        if not jobs:
            print("nothing to schedule: set MONEYHUB_BANK_SOURCE or MONEYHUB_RECEIPTS=1")
            return 0
        res = scheduler.run_due(jobs, cfg.data_dir, dry_run=a.dry_run)
        for name, row in res.items():
            print(f"{name}: {json.dumps(row)}")
        return 0 if all(row["state"] != "failed" for row in res.values()) else 1
    if not jobs:
        print("scheduler: nothing to schedule yet (set MONEYHUB_BANK_SOURCE or MONEYHUB_RECEIPTS=1); idling")
    scheduler.loop(jobs, cfg.data_dir)
    return 0


def _migrate_cmd(cfg, a) -> int:
    from contextlib import closing
    from . import __version__, backup, hubdb, migrations
    from .config import check_private_dir
    check_private_dir(cfg.data_dir)
    db = cfg.hub_db
    if not db.exists() and (a.status or a.baseline):
        print(f"app store {db}: not found" + ("; nothing to report" if a.status else ""))
        return 0 if a.status else 1
    if a.status:
        st = migrations.status(db)
        print(f"app store {db}: schema v{st['version']} of v{st['head']}")
        for p in st["pending"]:
            print(f"pending v{p['version']} {p['name']}")
        return 0
    try:
        with hubdb.store_lock(db):
            if a.baseline:
                conn = migrations.open_store(db)
                try:
                    migrations.baseline(conn)
                finally:
                    conn.close()
                print(f"app store {db}: stamped as baseline v{migrations.BASELINE}")
            st = migrations.status(db)
            with closing(migrations.open_store(db)) as conn:
                same = st["version"] and hubdb.get_setting(conn, hubdb.OPENED_BY) == __version__
            if st["version"] and (st["pending"] or not same):
                copy = backup.before_upgrade(cfg.data_dir, st["version"], with_files=True)
                print(f"backup {copy} ({size_text(copy.stat().st_size)})")
            res = migrations.run(db, target=a.target)
            if res["version"] == migrations.HEAD:
                with closing(migrations.open_store(db)) as conn, conn:
                    hubdb.set_setting(conn, hubdb.OPENED_BY, __version__)
                backup.upgraded(cfg.data_dir)
    except backup.BackupError as e:
        print(f"STOP: could not back the store up first: {e}")
        return 1
    except migrations.MigrationError as e:
        print(f"STOP: {e}")
        return 1
    if res["ran"]:
        print(f"app store {db}: migrated to v{res['version']} (ran {len(res['ran'])})")
    else:
        print(f"app store {db}: already at v{res['version']}")
    return 0


def _passwd_cmd() -> int:
    import getpass
    from . import auth
    if sys.stdin.isatty():
        pw = getpass.getpass("password: ")
        if pw != getpass.getpass("again: "):
            print("STOP: the passwords differ")
            return 1
    else:
        pw = sys.stdin.readline().rstrip("\r\n")
    if len(pw) < auth.MIN_PASSWORD:
        print(f"STOP: use at least {auth.MIN_PASSWORD} characters")
        return 1
    print(auth.hash_password(pw))
    return 0


PUSH_KEY_NEXT = """Made a push key for phone alerts. Next:
1. Put the two MONEYHUB_ lines in your settings file: ~/.config/plainbook/plainbook.env after a one-line install,
   .env with Docker. If you ended this command with >> and that file, they are there already.
2. Restart Plainbook: plainbook restart (with Docker: docker compose up -d).
3. Open Plainbook on your phone and turn on notifications in Settings."""


def _generate_push_key(cfg, key_set: bool) -> int:
    """Only the settings lines go to stdout, so `>>` can add them to the settings file; the rest is said on stderr."""
    from . import notify, webpush
    if key_set:
        print("STOP: a push key is already set (MONEYHUB_VAPID_KEY). To use it, run `plainbook push-key --write-public`", file=sys.stderr)
        return 1
    file = cfg.data_dir / notify.PUBLIC_FILE
    if file.exists():
        print("STOP: this Plainbook already has a push key, so its settings need the MONEYHUB_VAPID_KEY made with it. "
              f"If that is lost, delete {file} and run this again; every phone must then turn notifications on again", file=sys.stderr)
        return 1
    private, public = webpush.generate_key()
    cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        print(f"\n# Phone alerts. Keep this key private.\nMONEYHUB_NOTIFIER=webpush\nMONEYHUB_VAPID_KEY={private}", flush=True)
    except OSError as e:
        print(f"STOP: could not write the key: {e}. Remove any MONEYHUB_VAPID_KEY line it left in your settings file, then run this again", file=sys.stderr)
        return 1
    try:
        notify.write_public_key(cfg.data_dir, public)
    except OSError as e:
        print(f"STOP: the key is made, but its public half could not be saved in {cfg.data_dir}: {e}. "
              "Fix that, restart Plainbook, then run `plainbook push-key --write-public`", file=sys.stderr)
        return 1
    print(PUSH_KEY_NEXT, file=sys.stderr)
    if cfg.notifier not in ("", "none", "webpush"):
        print(f"This replaces MONEYHUB_NOTIFIER={cfg.notifier}: your reminders go to your phone instead.", file=sys.stderr)
    return 0


def _setup_code_cmd(cfg) -> int:
    from . import auth, hubdb
    from .config import check_private_dir
    check_private_dir(cfg.data_dir)
    if auth.configured(cfg):
        print("STOP: sign-in is set in the server's settings (MONEYHUB_PASSWORD, _HASH or _PIN); no setup code is needed")
        return 1
    from .api import Hub
    hub = Hub(cfg)
    try:
        made = hubdb.get_setting(hub.hub, auth.APP_PASSWORD_SETTING)
    finally:
        hub.close()
    if made:
        print("STOP: a password was created in the app already; sign in with it")
        return 1
    print(f"setup code {auth.make_setup_code(cfg.data_dir)} (works once; it replaces any earlier code)")
    return 0


def _sync_cmd(cfg, a) -> int:
    import signal
    import threading
    from . import scheduler, syncer
    from .config import check_private_dir
    from .sources import linkjob
    check_private_dir(cfg.data_dir)

    def on_term(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, on_term)
    if not a.watch:
        return _sync_once(cfg)
    from .sources import setup, active
    try:
        helper = setup.Helper(cfg)
    except Exception as e:
        print(f"setup: the app can't hand this helper bank keys ({e})", flush=True)
        helper = None
    worker = linkjob.LinkWorker(cfg)
    busy = threading.Event()
    while True:
        try:
            set_up = helper.tick() if helper else []
        except Exception as e:  # a bad file in link/ must not end the sync loop
            print(f"setup: {e}", flush=True)
            set_up = []
        for source in set_up:
            print(f"setup: {source} saved", flush=True)
            _sync_once(cfg, source)
        if (cfg.data_dir / syncer.MARKER).exists():
            _sync_once(cfg)
        jobs = [scheduler.Job("sync" if name == cfg.bank_source else f"sync-{name}", 14400 if name == "simplefin" else 1800,
                              lambda name=name: _sync_job(cfg, None if name == cfg.bank_source else name))
                for name in active(cfg)]
        for name, res in scheduler.run_due(jobs, cfg.data_dir, state_file=SYNC_STATE).items():
            if res["state"] != "wait":
                print(f"scheduler: {name} {res['state']}" + (f" ({res['error']})" if res.get("error") else ""), flush=True)
        if (worker.dir / linkjob.REQUEST).exists() and not busy.is_set():
            busy.set()

            def handle(worker=worker, busy=busy):
                try:
                    worker.once()
                finally:
                    busy.clear()

            threading.Thread(target=handle, daemon=True).start()
        time.sleep(2)


def _demo_cmd(cfg, a) -> int:
    from dataclasses import replace
    from . import fixture
    from .api import Hub
    from .server import serve
    ddir = cfg.data_dir / "demo"
    ddir.mkdir(parents=True, exist_ok=True, mode=0o700)
    for name in ("hub.sqlite", "hub.sqlite-wal", "hub.sqlite-shm"):
        (ddir / name).unlink(missing_ok=True)
    pin = None if cfg.no_auth else (cfg.pin or "demo")
    dcfg = replace(cfg, data_dir=ddir, bank_db=ddir / "bank.sqlite", statements=ddir / "bill-statements.jsonl", pin=pin,
                   bind=a.bind or cfg.bind, port=a.port or cfg.port, bank_source="demo")
    dcfg.validate()
    counts = fixture.build(dcfg.bank_db)
    hub = Hub(dcfg)
    try:
        fixture.seed_hub(hub, counts["payday_anchor"])
    finally:
        hub.close()
    if pin and not cfg.pin:
        print("demo sign-in PIN: demo")
    serve(dcfg)
    return 0


def _demo_hint(data_dir) -> str:
    """`plainbook demo` keeps its store under DATA_DIR/demo, so a key made there is unknown to DATA_DIR itself."""
    demo = data_dir / "demo"
    if (demo / "hub.sqlite").is_file():
        return f" (the demo keeps its data in {demo}: set MONEYHUB_DATA_DIR to that folder)"
    return ""


def _mcp_cmd(cfg) -> int:
    from .agents import mcp, tokens
    from .api import Hub
    raw = mcp.token_from_env()
    hub = Hub(cfg)
    try:
        grant = tokens.verify(hub.hub, raw)
        if grant is None:
            sys.stderr.write("plainbook: that agent token is unknown, expired or revoked" + _demo_hint(cfg.data_dir) + "\n")
            return 2
        return mcp.serve_stdio(hub, grant, current=lambda: tokens.verify(hub.hub, raw))
    finally:
        hub.close()


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if any("mha_" in str(item) for item in raw_argv):
        sys.stderr.write("plainbook: pass the agent token in MONEYHUB_AGENT_TOKEN or MONEYHUB_AGENT_TOKEN_FILE, never argv\n")
        return 2
    p = argparse.ArgumentParser(prog="plainbook")
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("serve")
    s.add_argument("--bind")
    s.add_argument("--port", type=int)
    dm = sub.add_parser("demo", help="build a demo database with made-up data in DATA_DIR/demo and run it")
    dm.add_argument("--bind")
    dm.add_argument("--port", type=int)
    sy = sub.add_parser("sync", help="run the configured bank source once, then match receipts and import bill statements")
    sy.add_argument("--watch", action="store_true", help="keep running: sync every 30 minutes (4 hours for SimpleFIN) and act on the app's resync and link requests")
    lk = sub.add_parser("link", help="run the sync helper once to finish one bank link request, then exit")
    lk.add_argument("--watch", action="store_true", help="keep running next to the app")
    lk.add_argument("--page", action="store_true", help="serve Plaid's page on this machine instead of the app's page")
    lk.add_argument("--bind", help="the private address to serve the link page on (with --page)")
    lk.add_argument("--port", type=int, help="the port to serve the link page on (with --page)")
    bk = sub.add_parser("bank-key", help="create a new bank key to lock saved bank logins")
    bko = bk.add_mutually_exclusive_group(required=True)
    bko.add_argument("--out", help="the file to write (the Docker secret)")
    bko.add_argument("--show", action="store_true", help="print the bank key the sync helper uses, to save a copy")
    bs = sub.add_parser("bank-settings", help="remove bank keys saved in the app (when the current ones are lost)")
    bs.add_argument("--forget", required=True, choices=("simplefin", "plaid"))
    bt = sub.add_parser("bank-token", help="encrypt a bank token from stdin into the bank store (never echoed)")
    bt.add_argument("--item", required=True, help="the item the token belongs to")
    bt.add_argument("--env", required=True, choices=("sandbox", "production"))
    bt.add_argument("--institution-name", help="the bank's name, when the item is new")
    im = sub.add_parser("import-file", help="import one CSV, OFX or QFX statement into your bank database")
    im.add_argument("path")
    im.add_argument("--format", choices=("csv", "ofx", "qfx"), help="defaults to the file extension")
    im.add_argument("--map", dest="mapping", help="CSV column mapping as JSON")
    im.add_argument("--preset", help="a saved CSV layout (signed-amount, debit-credit, card-positive, "
                                     "positional-no-header, quoted-withdrawal-deposit, iso-date-signed, card-clearing-date)")
    im.add_argument("--account", help="the account id to use when the statement has none")
    im.add_argument("--name", help="the bank's name in the app")
    im.add_argument("--currency", help="the ISO currency (default USD)")
    it = sub.add_parser("intake", help="add files to the intake folder and import what Plainbook recognizes (counts only)")
    it.add_argument("files", nargs="*", metavar="FILE")
    it.add_argument("--retry", metavar="SHA", help="re-run the parse and load of one catalogued file by its sha")
    it.add_argument("--watch", metavar="DIR", help="watch a folder and ingest each new file until stopped")
    it.add_argument("--account", help="the account id to use when the statement names none")
    it.add_argument("--institution", help="the bank's name in the app")
    it.add_argument("--currency", help="the ISO currency (default USD)")
    it.add_argument("--preset", help="a saved CSV layout to use instead of automatic column detection")
    f = sub.add_parser("fixture")
    f.add_argument("path")
    f.add_argument("--as-of")
    f.add_argument("--seed", type=int, default=7)
    sub.add_parser("check")
    mg = sub.add_parser("migrate", help="upgrade Plainbook's database to the latest version (safe to re-run)")
    mg.add_argument("--status", action="store_true", help="show the version and pending migrations; write nothing")
    mg.add_argument("--baseline", action="store_true", help="stamp an existing unversioned store as v1 instead of running it")
    mg.add_argument("--target", type=int, help="stop at this schema version")
    sub.add_parser("classify", help="profile the merchants; counts only (no model call)")
    b = sub.add_parser("bills-import")
    b.add_argument("file")
    pd = sub.add_parser("paydays")
    pd.add_argument("cadence", choices=["weekly", "biweekly", "monthly"])
    pd.add_argument("anchor")
    pc = sub.add_parser("plaid-cost")
    pcg = pc.add_mutually_exclusive_group(required=True)
    pcg.add_argument("--plan", choices=["trial", "pay-as-you-go", "growth", "custom", "unknown", "paid"])
    pcg.add_argument("--show", action="store_true")
    pcg.add_argument("--clear", action="store_true")
    pc.add_argument("--items-used", type=int, help="lifetime Production Items (Items ever created), from the Plaid dashboard; needed with --plan trial")
    sub.add_parser("reconcile")
    ex = sub.add_parser("export-staged")
    ex.add_argument("dir")
    im = sub.add_parser("import-staged")
    im.add_argument("dir")
    pr = sub.add_parser("push-run")
    g = pr.add_mutually_exclusive_group()
    g.add_argument("--queue", action="store_true", help="find and queue events only (no key needed); prints due=N")
    g.add_argument("--deliver", action="store_true", help="send what is due through the configured notifier")
    lf = sub.add_parser("logos-fetch", help="build the company-logo cache (outbound, and only with MONEYHUB_LOGOS=1; counts only)")
    lf.add_argument("--max", type=int, default=60, help="try at most N merchants not in the cache yet, most charges first; cached ones are skipped before N is counted, "
                         "so a rerun tries the next N (left= says how many are still untried)")
    lf.add_argument("--retry", action="store_true", help="try earlier misses again")
    lf.add_argument("--dry-run", action="store_true", help="count what would be tried; no network, nothing written")
    tp = sub.add_parser("trial-push", help="tell you at 7 days and 1 day before a confirmed free trial converts (counts only)")
    tp.add_argument("--dry-run", action="store_true", help="count what is due; nothing is sent or recorded")
    tp.add_argument("--now", help="the local time to act as (tests and replay), YYYY-MM-DDTHH:MM")
    tsg = sub.add_parser("trials-suggest", help="propose free trials from the evidence; they wait on your tick in the app (counts only)")
    tsg.add_argument("--dry-run", action="store_true", help="count what would be proposed; nothing is written")
    pk = sub.add_parser("push-key")
    g = pk.add_mutually_exclusive_group(required=True)
    g.add_argument("--generate", action="store_true", help="make a key for phone alerts and print its settings lines")
    g.add_argument("--write-public", action="store_true", help="publish the public half of the key you set")
    sub.add_parser("receipts-categorize")
    sub.add_parser("receipts-match")
    rr = sub.add_parser("receipts-reconcile")
    rr.add_argument("--counts", action="store_true", required=True, help="print check ids, pass/fail and counts only")
    st = sub.add_parser("import-statements")
    st.add_argument("path", nargs="?", help="the statements file (default: MONEYHUB_STATEMENTS)")
    st.add_argument("--dry-run", action="store_true", help="validate and count; the store is opened read-only")
    fo = sub.add_parser("folders")
    fo.add_argument("--json", action="store_true")
    sp = sub.add_parser("spend")
    spg = sp.add_mutually_exclusive_group(required=True)
    spg.add_argument("--folder", metavar="NAME")
    spg.add_argument("--category", metavar="ID")
    spg.add_argument("--all", action="store_true")
    sp.add_argument("--period", required=True)
    sp.add_argument("--json", action="store_true")
    ss = sub.add_parser("subs-suggest", help="propose subscriptions from the evidence; they wait on your tick in the app (counts only)")
    ss.add_argument("--seed", help="your own facts: a 0600 JSON file (label, amount_cents, cadence, next_date, ends_on, tags, match)")
    ss.add_argument("--dry-run", action="store_true", help="count what would be proposed; nothing is written")
    ea = sub.add_parser("entry-add", help="one money entry from your own words; exit 2 when the line is not one")
    ea.add_argument("--text", required=True)
    ea.add_argument("--ref", help="an id for the line: a resend is the same entry")
    ea.add_argument("--source", default="cli", choices=("cli", "app", "import"))
    ea.add_argument("--today", help="the day the line was sent (YYYY-MM-DD): 'yesterday' is the day before it")
    ea.add_argument("--json", action="store_true")
    sl = sub.add_parser("subs-list", help="list every bill and subscription you added yourself (read-only)")
    sl.add_argument("--json", action="store_true")
    bk = sub.add_parser("backup", help="save a backup archive of Plainbook's database and your files")
    bk.add_argument("--out", help="where to write the archive (default: DATA_DIR/backups)")
    bk.add_argument("--no-files", action="store_true", help="databases and imports only; skip receipt photos and the logo cache")
    rs = sub.add_parser("restore", help="restore a backup archive into DATA_DIR; stop Plainbook first")
    rs.add_argument("file")
    rs.add_argument("--force", action="store_true", help="replace the current files; they move to pre-restore-<time>/, never deleted")
    rs.add_argument("--reset-access", action="store_true",
                    help="end restored sign-ins, passkeys, assistant and upload keys and push subscriptions, and remove the in-app password")
    rs.add_argument("--dry-run", action="store_true", help="check the archive and print counts; write nothing")
    sc = sub.add_parser("schedule", help="run background jobs (sync, push, receipts, backup, audit, uploads) on a timer")
    sc.add_argument("--once", action="store_true", help="run what is due, then exit")
    sc.add_argument("--dry-run", action="store_true", help="list what is due; nothing is run")
    sc.add_argument("--jobs", default="sync,push,receipts,backup,audit,uploads",
                    help="comma list of sync, push, receipts, backup, audit, uploads")
    sc.add_argument("--interval", type=int, help="override every job's interval, in seconds")
    sh = sub.add_parser("short", help="run a shorthand command: bal, spent, due, subs, txn, cats, trial")
    sh.add_argument("name")
    sh.add_argument("args", nargs=argparse.REMAINDER)
    sub.add_parser("aliases", help="print shell alias lines for the shorthand commands")
    sub.add_parser("passwd-hash", help="read a password from stdin and print the MONEYHUB_PASSWORD_HASH value")
    sub.add_parser("setup-code", help="print a new one-time code for creating the password in the app (first run only)")
    mc = sub.add_parser("mcp", help="serve Plainbook's assistant tools over MCP on stdin/stdout")
    mc.add_argument("--stdio", action="store_true", required=True, help="the stdio transport")
    from . import plugins as pluginmod
    from .config import Config
    cfg = Config()
    registry = pluginmod.load(cfg.plugins, reserved=sub.choices)
    for name, (_, text) in registry.commands.items():
        sub.add_parser(name, help=text or "plugin command", add_help=False)
    a, rest = p.parse_known_args(argv)
    if a.cmd is None:
        a.cmd, a.bind, a.port = "serve", None, None
    if a.cmd == "short":
        from . import shorthand
        return shorthand.main([a.name, *a.args])
    if a.cmd == "aliases":
        from . import shorthand
        print(shorthand.alias_lines())
        return 0
    if a.cmd in registry.commands:
        return int(registry.commands[a.cmd][0](rest, cfg) or 0)
    if rest:
        p.error("unrecognized arguments: " + " ".join(rest))

    if a.cmd == "fixture":
        from .fixture import build
        counts = build(Path(a.path), date.fromisoformat(a.as_of) if a.as_of else None, seed=a.seed)
        print(f"wrote {a.path}: {counts}")
        return 0

    if a.cmd == "entry-add":
        import os
        from . import entries, hubdb
        from .receipts import store as rstore
        try:
            today = date.fromisoformat(a.today or os.environ.get("MONEYHUB_TODAY") or date.today().isoformat())
        except ValueError:
            print(json.dumps({"ok": False, "error": "bad --today"}) if a.json else "STOP: bad --today")
            return 1
        try:
            conn = rstore.open_store(cfg.hub_db)
        except rstore.StoreMismatch as e:
            print(json.dumps({"ok": False, "error": str(e)}) if a.json else f"STOP: {e}")
            return 1
        try:
            tax = hubdb.load_taxonomy(conn)
            merchants = {r["merchant_key"]: r for r in hubdb.rows(conn, "SELECT * FROM merchants")}
            row = entries.add(conn, a.text, today, tax, merchants, a.source, a.ref, hubdb.now())
        except entries.NotAnEntry as e:
            print(json.dumps({"ok": False, "not_an_entry": str(e)}) if a.json else f"not an entry: {e}")
            return 2
        finally:
            conn.close()
        out = {"ok": True, "id": row["id"], "date": row["date"], "amount_cents": row["amount_cents"], "note": row["note"],
               "category": row["category"], "category_label": tax.label(row["category"]), "suggested": row["cat_state"] != "user",
               "duplicate": row["duplicate"]}
        print(json.dumps(out) if a.json else f"entry {out['id']}: {out['date']} {out['amount_cents'] / 100:.2f} {out['category_label']}")
        return 0
    if a.cmd == "mcp":
        return _mcp_cmd(cfg)
    if a.cmd == "serve":
        if a.bind:
            cfg.bind = a.bind
        if a.port:
            cfg.port = a.port
        cfg.validate()
        from .server import serve
        serve(cfg)
        return 0
    if a.cmd == "check":
        from .source import MoneySource
        ms = MoneySource(cfg.bank_db)
        st = ms.sync_status()
        print(f"bank: {cfg.bank_db} transactions={st['transactions']} accounts={len(ms.accounts())} last_ok={st['last_ok_at']}")
        print(f"hub store: {cfg.hub_db}")
        return 0
    if a.cmd == "backup":
        from . import backup
        from .config import check_private_dir
        check_private_dir(cfg.data_dir)
        try:
            r = backup.create(cfg.data_dir, Path(a.out) if a.out else None, with_files=not a.no_files)
        except backup.BackupError as e:
            print(f"STOP: {e}")
            return 1
        print(f"backup {r['file']} ({size_text(r['bytes'])}, {r['files']} files, schema v{r['schema']})")
        return 0
    if a.cmd == "restore":
        from . import backup
        from .config import check_private_dir
        check_private_dir(cfg.data_dir)
        try:
            if a.reset_access and cfg.no_auth:
                raise backup.BackupError("Turn off MONEYHUB_NO_AUTH before resetting access.")
            r = backup.restore(Path(a.file), cfg.data_dir, force=a.force, dry_run=a.dry_run, reset_access=a.reset_access)
        except (backup.BackupError, FileNotFoundError) as e:
            print(f"STOP: {e}")
            return 1
        tail = f", old files in {r['moved_aside']}" if r.get("moved_aside") else ""
        print(f"restore {a.file}: {r['files']} files, schema v{r['schema']}{' (dry run)' if r.get('dry_run') else ''}{tail}")
        if not a.dry_run:
            if a.reset_access:
                print("Access reset. Sessions, passkeys, assistant keys, receipt upload keys and push subscriptions ended. The in-app password was removed.")
                print("Keep the app private. Check the server password or PIN before restart. If neither is set, use the new setup code at startup.")
            else:
                print("Keep the app private. This backup can bring back an old password, sessions, passkeys, assistant keys, receipt upload keys and push subscriptions.")
                print("Review them before allowing access. If in doubt, restore again with --force --reset-access before restarting.")
        return 0
    if a.cmd == "schedule":
        return _schedule_cmd(cfg, a)
    if a.cmd == "passwd-hash":
        return _passwd_cmd()
    if a.cmd == "setup-code":
        return _setup_code_cmd(cfg)
    if a.cmd == "push-key":
        import os
        from . import notify, webpush
        from .config import check_private_dir
        check_private_dir(cfg.data_dir)
        from .secretstore import SecretError, default_store
        try:
            key = default_store().get("MONEYHUB_VAPID_KEY")
        except SecretError as e:
            print(f"STOP: {e}", file=sys.stderr)
            return 1
        if a.generate:
            return _generate_push_key(cfg, bool(key))
        if not key:
            print("STOP: MONEYHUB_VAPID_KEY (or MONEYHUB_VAPID_KEY_FILE) is not set. Make a key with `plainbook push-key --generate`")
            return 1
        try:
            pub = webpush.public_from_private(key)
        except webpush.PushUnavailable as e:
            print(f"STOP: {e}")
            return 1
        notify.write_public_key(cfg.data_dir, pub)
        print(f"public key written to {cfg.data_dir / notify.PUBLIC_FILE}")
        return 0
    if a.cmd == "receipts-categorize":
        from .config import check_private_dir
        from .receipts import categorize, store as rstore
        check_private_dir(cfg.data_dir)
        conn = rstore.open_store(cfg.hub_db)
        try:
            print("receipts-categorize " + json.dumps(categorize.run_all(conn, cfg.bank_db)))
        finally:
            conn.close()
        return 0
    if a.cmd == "receipts-match":
        from . import heavylock
        from .config import check_private_dir
        from .receipts import match, store as rstore
        check_private_dir(cfg.data_dir)
        conn = rstore.open_store(cfg.hub_db)
        try:
            with heavylock.hold(cfg.data_dir):
                print("receipts-match " + json.dumps(match.run_job(conn, cfg.bank_db)))
        finally:
            conn.close()
        return 0
    if a.cmd == "sync":
        return _sync_cmd(cfg, a)
    if a.cmd == "link":
        return _link_cmd(cfg, a)
    if a.cmd == "bank-key":
        return _bank_key_cmd(a)
    if a.cmd == "bank-settings":
        from .sources import setup
        gone = setup.forget(cfg.bank_db, a.forget)
        print(f"{a.forget}: the keys saved in the app are gone; set them up again in the app" if gone
              else f"{a.forget}: no keys were saved in the app")
        return 0
    if a.cmd == "bank-token":
        return _bank_token_cmd(cfg, a)
    if a.cmd == "import-file":
        return _import_cmd(cfg, a)
    if a.cmd == "intake":
        return _intake_cmd(cfg, a)
    if a.cmd == "demo":
        return _demo_cmd(cfg, a)
    if a.cmd == "migrate":
        return _migrate_cmd(cfg, a)
    if a.cmd == "trial-push":
        import os
        from datetime import datetime
        from . import hubdb, notifier as notifiermod, trials
        from .config import check_private_dir
        check_private_dir(cfg.data_dir)
        conn = hubdb.open_hub(cfg.hub_db)
        try:
            rows = hubdb.rows(conn, "SELECT id, label, state, active, trial_state, trial_ends_on FROM bills WHERE trial_state='confirmed' AND active=1")
            now = datetime.fromisoformat(a.now) if a.now else datetime.now()
            try:
                nt = notifiermod.from_config(cfg, conn=conn)
            except notifiermod.NotifierError as e:
                print(f"STOP: {e}")
                return 1
            if nt.name == "none":
                res = trials.run(rows, cfg.data_dir, now, lambda ev: False, dry_run=True)
                print("trial-push " + json.dumps({**res, "notifier": "none"}))
                return 0
            app = os.environ.get("MONEYHUB_APP_URL")
            res = trials.run(rows, cfg.data_dir, now, trials.notifier_sender(nt, app.rstrip("/") + "/#/recurring" if app else None), dry_run=a.dry_run)
            print("trial-push " + json.dumps(res))
            return 1 if res["failed"] else 0
        finally:
            conn.close()
    if a.cmd == "import-statements":
        from . import statements
        from .config import check_private_dir
        check_private_dir(cfg.data_dir)
        conn = statements.open_store(cfg.hub_db, readonly=a.dry_run)
        try:
            r = statements.import_file(conn, Path(a.path) if a.path else cfg.statements, dry_run=a.dry_run)
        finally:
            conn.close()
        print("import-statements " + json.dumps(r))
        return 2 if r["file"] == "refused" else 0

    if a.cmd == "spend":
        from . import folders
        from .api import _today
        try:
            period = folders.parse_period(a.period, _today())
        except ValueError as e:
            print(json.dumps({"error": str(e), "grammar": folders.PERIOD_GRAMMAR}) if a.json else str(e))
            return 2

    from .api import Hub
    from .config import check_private_dir
    check_private_dir(cfg.data_dir)
    hub = Hub(cfg)
    try:
        if a.cmd in ("folders", "spend"):
            return _folders_cmd(hub, a, period if a.cmd == "spend" else None)
        if a.cmd == "subs-suggest":
            from . import hubdb, subsuggest
            for f in (a.seed,):
                if f and Path(f).exists() and (Path(f).stat().st_mode & 0o077):
                    print(f"STOP: {f} must be 0600 (private data)")
                    return 1
            d = hub.data()
            listed = {b["merchant_key"] for b in d["bills"]["bills"] if b.get("matched") and b.get("merchant_key")}
            rows = subsuggest.suggest(d["txns"], d["recurring"], d["tax"], d["as_of"], subsuggest.read_seed(a.seed), listed)
            if a.dry_run:
                print(f"proposed={len(rows)} "
                      f"with_end_date={sum(1 for r in rows if r.get('ends_on'))} live_priced={sum(1 for r in rows if r.get('price_source'))}")
                return 0
            with hub.lock:
                counts = subsuggest.store(hub.hub, rows, hubdb.now())
            hub._bump()
            print(" ".join(f"{k}={v}" for k, v in counts.items()))
            return 0
        if a.cmd == "trials-suggest":
            from . import hubdb, trials
            d = hub.data()
            rows = trials.from_series(d["txns"], d["recurring"], d["as_of"])
            if a.dry_run:
                print(f"proposed={len(rows)} converted={sum(1 for r in rows if r['converted'])}")
                return 0
            with hub.lock:
                counts = trials.store(hub.hub, rows, hubdb.now(), d["tax"].nodes)
            hub._bump()
            print(" ".join(f"{k}={v}" for k, v in counts.items()))
            return 0
        if a.cmd == "subs-list":
            from . import subsuggest
            rows = subsuggest.keyed_list(hub)
            if a.json:
                print(json.dumps(rows))
            else:
                print(f"keyed={len(rows)} confirmed={sum(1 for r in rows if r['state'] == 'confirmed')} "
                      f"suggested={sum(1 for r in rows if r['state'] == 'suggested')} declined={sum(1 for r in rows if r['state'] == 'declined')} "
                      f"ended={sum(1 for r in rows if r['ended'])}")
            return 0
        if a.cmd == "classify":
            from . import classify
            prof = classify.profile(hub.data()["txns"])
            print(f"clusters={len(prof)} spend={sum(1 for x in prof if not x['inflow'])} inflow={sum(1 for x in prof if x['inflow'])}")
            return 0
        if a.cmd == "bills-import":
            from . import bills
            rows = bills.parse_list(Path(a.file).read_text())
            n = 0
            for r in rows:
                if hub.hub.execute("SELECT 1 FROM bills WHERE label=? AND source='list'", (r["label"],)).fetchone():
                    continue
                hub.add_bill({**r, "source": "list"})
                n += 1
            print(f"bills imported: {n} new of {len(rows)} lines")
            return 0
        if a.cmd == "paydays":
            from . import hubdb
            date.fromisoformat(a.anchor)
            hubdb.set_setting(hub.hub, "paydays", json.dumps({"cadence": a.cadence, "anchor": a.anchor, "source": "calendar"}))
            print("paydays recorded")
            return 0
        if a.cmd == "plaid-cost":
            from . import connections, hubdb
            if a.plan:
                used = 0 if a.items_used is None and a.plan != "trial" else a.items_used
                if used is None or not 0 <= used <= 1000:
                    print("STOP: --items-used N is required: the lifetime Production Items your Plaid dashboard shows")
                    return 1
                hubdb.set_setting(hub.hub, connections.COST_SETTING, json.dumps(connections.plan_record(a.plan, used)))
            elif a.clear:
                hub.hub.execute("DELETE FROM settings WHERE key=?", (connections.COST_SETTING,))
            served, rec = connections.current_cost(hub.hub, hub.money.items())["add_bank"], connections.recorded_plan(hub.hub)
            print(f"plaid cost: {'recorded ' + json.dumps(rec) if rec else 'no plan recorded'}; "
                  f"Add a bank {'on' if served['available'] else 'off'}: {served['text']}")
            return 0
        if a.cmd == "export-staged":
            from . import hubdb
            out = Path(a.dir)
            out.mkdir(parents=True, exist_ok=True, mode=0o700)
            payload = {
                "taxonomy": hubdb.rows(hub.hub, "SELECT * FROM taxonomy WHERE source != 'default'"),
                "merchants": hubdb.rows(hub.hub, "SELECT * FROM merchants"),
                "bills": hubdb.rows(hub.hub, "SELECT * FROM bills"),
                "paydays": hubdb.get_setting(hub.hub, "paydays"),
                "settings": {},
            }
            p = out / "staged.json"
            p.write_text(json.dumps(payload))
            p.chmod(0o600)
            print(f"staged: {len(payload['taxonomy'])} taxonomy nodes, {len(payload['merchants'])} merchants, {len(payload['bills'])} bills, paydays={'yes' if payload['paydays'] else 'no'}")
            return 0
        if a.cmd == "import-staged":
            from . import hubdb
            payload = json.loads((Path(a.dir) / "staged.json").read_text())
            n = {"taxonomy": 0, "merchants": 0, "bills": 0}
            for t in payload.get("taxonomy") or []:
                if not hub.hub.execute("SELECT 1 FROM taxonomy WHERE id=?", (t["id"],)).fetchone():
                    hub.hub.execute("INSERT INTO taxonomy(id, parent_id, label, role, sort, archived, merged_into, source, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                    (t["id"], t["parent_id"], t["label"], t["role"], t["sort"], t["archived"], t["merged_into"], t["source"], t["created_at"], t["updated_at"]))
                    n["taxonomy"] += 1
            for m in payload.get("merchants") or []:
                cur = hub.hub.execute("SELECT source, category FROM merchants WHERE merchant_key=?", (m["merchant_key"],)).fetchone()
                if cur and cur["category"] and cur["source"] in ("user", None):
                    continue
                hub.hub.execute("INSERT INTO merchants(merchant_key, label, category, updated_at, confidence, source, what, reason, confirmed, kind) VALUES(?,?,?,?,?,?,?,?,?,?) "
                                "ON CONFLICT(merchant_key) DO UPDATE SET category=excluded.category, confidence=excluded.confidence, source=excluded.source, what=excluded.what, "
                                "reason=excluded.reason, confirmed=excluded.confirmed, kind=excluded.kind, updated_at=excluded.updated_at, label=COALESCE(merchants.label, excluded.label)",
                                (m["merchant_key"], m["label"], m["category"], m["updated_at"], m["confidence"], m["source"], m["what"], m["reason"], m["confirmed"], m["kind"]))
                n["merchants"] += 1
            for b in payload.get("bills") or []:
                if not hub.hub.execute("SELECT 1 FROM bills WHERE label=? AND source=?", (b["label"], b["source"])).fetchone():
                    hub.hub.execute("INSERT INTO bills(label, due_day, amount_cents, variable, series_key, category, paid_from, source, note, active, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                    (b["label"], b["due_day"], b["amount_cents"], b["variable"], b["series_key"], b["category"], b["paid_from"], b["source"], b["note"], b["active"], b["created_at"], b["updated_at"]))
                    n["bills"] += 1
            n["bill_updates"] = n["bill_updates_skipped"] = 0
            allowed = {"series_key", "category", "paid_from", "note"}
            for u in payload.get("bill_updates") or []:
                cur = hub.hub.execute("SELECT * FROM bills WHERE id=?", (u.get("id"),)).fetchone()
                sets = {k: v for k, v in (u.get("set") or {}).items() if k in allowed}
                if not cur or cur["label"] != u.get("label") or cur["updated_at"] != u.get("expect_updated_at") or not sets:
                    n["bill_updates_skipped"] += 1
                    continue
                if "category" in sets and sets["category"] not in hubdb.load_taxonomy(hub.hub).nodes:
                    n["bill_updates_skipped"] += 1
                    continue
                cols = ", ".join(f"{k}=?" for k in sets)
                hub.hub.execute(f"UPDATE bills SET {cols}, updated_at=? WHERE id=?", (*sets.values(), hubdb.now(), u["id"]))
                n["bill_updates"] += 1
            if payload.get("paydays") and not hubdb.get_setting(hub.hub, "paydays"):
                hubdb.set_setting(hub.hub, "paydays", payload["paydays"])
            for k, v in (payload.get("settings") or {}).items():
                if k == "plaid.cost" or k.startswith("auth."):
                    continue
                if not hubdb.get_setting(hub.hub, k):
                    hubdb.set_setting(hub.hub, k, v)
            print(f"imported: {n}")
            return 0
        if a.cmd == "logos-fetch":
            from . import logos
            print("logos-fetch " + json.dumps(logos.run(hub.data()["txns"], cfg.data_dir, max_n=a.max, retry=a.retry, dry_run=a.dry_run)))
            return 0
        if a.cmd == "push-run":
            import os
            from . import notify
            phase = "queue" if a.queue else "deliver" if a.deliver else "all"
            from .secretstore import default_store
            secrets = default_store()
            res = notify.run(hub, key=secrets.get("MONEYHUB_VAPID_KEY"), subject=secrets.get("MONEYHUB_PUSH_SUB"), phase=phase)
            print(json.dumps(res))
            if phase == "queue":
                print(f"due={res.get('due', 0)}")
            return 0
        if a.cmd == "receipts-reconcile":
            r = hub.reconcile()
            counts = {"receipts": {k: n for k, n in hub.hub.execute("SELECT status, count(*) FROM receipts GROUP BY status")},
                      "links": {k: n for k, n in hub.hub.execute("SELECT state, count(*) FROM receipt_links GROUP BY state")},
                      "receipt_split_rows": hub.hub.execute("SELECT count(*) FROM txn_splits WHERE source='receipt'").fetchone()[0],
                      "transactions": r["transactions"]}
            print(json.dumps({"ok": r["ok"], "checks": [{"id": c["id"], "ok": c["ok"]} for c in r["checks"]], "counts": counts}))
            return 0 if r["ok"] else 1
        if a.cmd == "reconcile":
            r = hub.reconcile()
            for c in r["checks"]:
                print(f"{'PASS' if c['ok'] else 'FAIL'} {c['label']}: {c['detail']}")
            print(f"{'all checks pass' if r['ok'] else 'CHECKS FAILED'} over {r['transactions']} transactions, {r['accounts']} accounts")
            return 0 if r["ok"] else 1
    finally:
        hub.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
