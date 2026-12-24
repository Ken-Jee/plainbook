from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from moneyhub_oss import backup, cli, hubdb, migrations

PHOTO = b"\xff\xd8\xff\xe0synthetic"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir(mode=0o700)
        conn = hubdb.open_hub(self.data / "hub.sqlite")
        try:
            hubdb.set_setting(conn, "paydays", json.dumps({"cadence": "biweekly", "anchor": "2030-06-01"}))
            stamp = hubdb.now()
            conn.execute("INSERT INTO bills(label, due_day, amount_cents, source, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                         ("Rent", 1, 180000, "manual", stamp, stamp))
        finally:
            conn.close()
        bank = sqlite3.connect(self.data / "bank.sqlite")
        try:
            bank.execute("CREATE TABLE accounts(account_id TEXT PRIMARY KEY, name TEXT)")
            bank.execute("INSERT INTO accounts VALUES('acct-1', 'Checking')")
            bank.commit()
        finally:
            bank.close()
        (self.data / "receipts").mkdir(mode=0o700)
        (self.data / "receipts" / "shot.jpg").write_bytes(PHOTO)
        (self.data / "logos").mkdir(mode=0o700)
        (self.data / "logos" / "manifest.json").write_text("{}")
        (self.data / "intake").mkdir(mode=0o700)
        (self.data / "intake" / "abc").write_bytes(b"statement")

    def tearDown(self):
        self.tmp.cleanup()

    def settings(self, data_dir: Path) -> str | None:
        conn = sqlite3.connect(data_dir / "hub.sqlite")
        try:
            row = conn.execute("SELECT value FROM settings WHERE key='paydays'").fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def fresh(self, name: str = "fresh") -> Path:
        d = self.root / name
        d.mkdir(mode=0o700)
        return d


class CreateAndRestore(Fixture):
    def test_the_archive_holds_a_consistent_store_and_your_files(self):
        got = backup.create(self.data, now=None)
        self.assertEqual(got["schema"], migrations.HEAD)
        archive = Path(got["file"])
        self.assertTrue(archive.name.startswith("moneyhub-"))
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(archive.parent.stat().st_mode), 0o700)
        self.assertFalse(list(archive.parent.glob(".backup-*")), "the scratch dir is cleaned up")
        self.assertFalse(list(archive.parent.glob("*.part")))
        manifest = backup.inspect(archive)
        names = {e["name"] for e in manifest["files"]}
        self.assertEqual(names, {"hub.sqlite", "bank.sqlite", "receipts/shot.jpg", "logos/manifest.json", "intake/abc"})
        self.assertEqual(manifest["format"], backup.FORMAT)

    def test_restore_round_trips_into_a_clean_dir(self):
        archive = Path(backup.create(self.data)["file"])
        target = self.fresh()
        got = backup.restore(archive, target)
        self.assertTrue(got["ok"])
        self.assertEqual(got["files"], 5)
        self.assertEqual(got["schema"], migrations.HEAD)
        self.assertIsNone(got["moved_aside"])
        self.assertEqual(self.settings(target), json.dumps({"cadence": "biweekly", "anchor": "2030-06-01"}))
        self.assertEqual((target / "receipts" / "shot.jpg").read_bytes(), PHOTO)
        conn = sqlite3.connect(target / "hub.sqlite")
        try:
            self.assertEqual(conn.execute("SELECT label, amount_cents FROM bills").fetchall(), [("Rent", 180000)])
            self.assertEqual(conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], migrations.HEAD)
        finally:
            conn.close()
        for name in ("hub.sqlite", "bank.sqlite", "receipts/shot.jpg", "logos/manifest.json"):
            self.assertEqual(stat.S_IMODE((target / name).stat().st_mode), 0o600, name)
        self.assertEqual(hubdb.migrate_only(target / "hub.sqlite"), list(range(1, migrations.HEAD + 1)))

    def test_a_restore_never_deletes_the_store_that_is_there(self):
        archive = Path(backup.create(self.data)["file"])
        conn = hubdb.open_hub(self.data / "hub.sqlite")
        hubdb.set_setting(conn, "paydays", "changed since the backup")
        conn.execute("INSERT INTO bills(label, due_day, amount_cents, source, created_at, updated_at) VALUES('Later', 2, 100, 'manual', ?, ?)",
                     (hubdb.now(), hubdb.now()))
        conn.close()
        with self.assertRaises(backup.BackupError) as e:
            backup.restore(archive, self.data)
        self.assertIn("--force", str(e.exception))
        self.assertEqual(self.settings(self.data), "changed since the backup")
        self.assertEqual(backup.restore(archive, self.data, dry_run=True)["files"], 5, "a dry run replaces nothing")
        self.assertEqual(self.settings(self.data), "changed since the backup")
        got = backup.restore(archive, self.data, force=True)
        aside = Path(got["moved_aside"])
        self.assertTrue(aside.is_dir())
        self.assertEqual(stat.S_IMODE(aside.stat().st_mode), 0o700)
        self.assertEqual(self.settings(aside), "changed since the backup", "the old store is kept, not deleted")
        self.assertEqual(self.settings(self.data), json.dumps({"cadence": "biweekly", "anchor": "2030-06-01"}))
        self.assertFalse(list(self.data.glob("*.part")))
        self.assertFalse(list(self.data.glob(".restore-*")))

    def test_a_restore_right_after_a_cut_off_write(self):
        """The journal of the old bank file must not be undone into the restored one."""
        live = self.root / "live.sqlite"
        with sqlite3.connect(live) as c:
            c.execute("CREATE TABLE t(x)")
            c.executemany("INSERT INTO t VALUES(?)", [("old" * 300,)] * 400)
        c.close()
        shutil.copy(live, self.data / "bank.sqlite")
        archive = Path(backup.create(self.data)["file"])
        with sqlite3.connect(live) as c:
            c.execute("UPDATE t SET x=?", ("new" * 300,))
        c.execute("PRAGMA cache_size=2")
        c.execute("UPDATE t SET x='half written'")
        for end in ("", "-journal"):
            shutil.copy(f"{live}{end}", self.data / f"bank.sqlite{end}")
        c.close()
        backup.restore(archive, self.data, force=True)
        with sqlite3.connect(self.data / "bank.sqlite") as c:
            self.assertEqual(c.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
            self.assertEqual(c.execute("SELECT count(*), min(x), max(x) FROM t").fetchone(), (400, "old" * 300, "old" * 300))
        c.close()

    def test_a_backup_without_files_leaves_the_photos_that_are_there(self):
        archive = Path(backup.create(self.data, with_files=False)["file"])
        inbox = self.data / "file-uploads"
        inbox.mkdir(mode=0o700)
        (inbox / "later.upload").write_bytes(b"x")
        got = backup.restore(archive, self.data, force=True)
        self.assertEqual((self.data / "receipts" / "shot.jpg").read_bytes(), PHOTO)
        self.assertTrue((self.data / "intake" / "abc").is_file())
        self.assertFalse(inbox.exists(), "a waiting upload belongs to the databases that were replaced")
        self.assertTrue((Path(got["moved_aside"]) / "file-uploads" / "later.upload").is_file())

    def test_a_backup_folder_without_hard_links_still_gets_its_backup(self):
        with mock.patch("os.link", side_effect=PermissionError(1, "Operation not permitted")):
            made = backup.create(self.data, self.root / "usb")
        self.assertTrue(Path(made["file"]).is_file())
        self.assertEqual([p.name for p in (self.root / "usb").iterdir()], [Path(made["file"]).name])

    def test_health_tells_when_backups_stopped(self):
        now = datetime(2030, 6, 15, 12, tzinfo=timezone.utc)
        def job(at, state="ok", **kw):
            (self.data / "schedule.json").write_text(json.dumps({"jobs": {"backup": {"at": at, "state": state, "error": None, **kw}}}))
        self.assertIsNone(backup.health(self.data, now), "no background job has run here")
        job("2030-06-15T03:00:00+00:00")
        self.assertEqual(backup.health(self.data, now), {"last_ok_at": "2030-06-15T03:00:00+00:00", "late": False, "error": None})
        job("2030-06-12T03:00:00+00:00")
        self.assertTrue(backup.health(self.data, now)["late"], "the jobs themselves stopped")
        job("2030-06-15T11:00:00+00:00", "failed", error="RuntimeError: No space left on device", ok_at="2030-06-14T03:00:00+00:00")
        self.assertEqual(backup.health(self.data, now), {"last_ok_at": "2030-06-14T03:00:00+00:00", "late": False, "error": "No space left on device"})
        job("2030-06-15T11:00:00+00:00", "failed", error="RuntimeError: No space left on device")
        self.assertEqual(backup.health(self.data, now), {"last_ok_at": None, "late": True, "error": "No space left on device"})
        archive = Path(backup.create(self.data)["file"])
        archive = archive.rename(archive.with_name("moneyhub-20300614T090000Z.tar.gz"))
        os.utime(archive, (datetime(2030, 6, 14, 9, tzinfo=timezone.utc).timestamp(),) * 2)
        self.assertEqual(backup.health(self.data, now)["last_ok_at"], "2030-06-14T09:00:00+00:00", "a backup made by hand counts")
        archive.with_name("moneyhub-20310614T090000Z.tar.gz").write_bytes(b"from a wrong clock")
        self.assertEqual(backup.health(self.data, now)["last_ok_at"], "2030-06-14T09:00:00+00:00")

    def test_health_is_quiet_about_a_running_sync_and_a_job_that_was_turned_off(self):
        now = datetime(2030, 6, 15, 12, tzinfo=timezone.utc)
        def health(**jobs):
            (self.data / "schedule.json").write_text(json.dumps({"jobs": jobs}))
            return backup.health(self.data, now)
        busy = {"at": "2030-06-15T11:59:00+00:00", "state": "failed", "error": "BackupError: background job active; retry backup after it finishes"}
        self.assertEqual(health(backup=busy), {"last_ok_at": None, "late": False, "error": None})
        self.assertTrue(health(backup={**busy, "since": "2030-06-13T11:00:00+00:00"})["late"], "but not for days")
        old = {"at": "2030-06-12T03:00:00+00:00", "state": "ok", "error": None, "ok_at": "2030-06-12T03:00:00+00:00"}
        self.assertTrue(health(backup=old, push=old)["late"], "every job stopped")
        self.assertFalse(health(backup=old, push={"at": "2030-06-15T11:58:00+00:00"})["late"], "the others run without it")
        self.assertTrue(health(backup={**old, "started": "2030-06-15T03:00:00+00:00"}, push={"at": "2030-06-15T11:58:00+00:00"})["late"],
                        "it is on the list, but never comes to an end")
        self.assertTrue(health(backup=old, push={"at": "2031-06-15T11:58:00+00:00"})["late"], "a wrong clock saved that time")

    def test_a_restore_refuses_when_only_a_data_file_is_already_there(self):
        archive = Path(backup.create(self.data)["file"])
        target = self.fresh("partial")
        (target / "bill-statements.jsonl").write_text("old\n")
        with self.assertRaises(backup.BackupError) as e:
            backup.restore(archive, target)
        self.assertIn("--force", str(e.exception))
        self.assertIn("bill-statements.jsonl", str(e.exception))
        self.assertEqual((target / "bill-statements.jsonl").read_text(), "old\n")
        got = backup.restore(archive, target, force=True)
        self.assertTrue(Path(got["moved_aside"]).is_dir())
        self.assertEqual((target / "receipts" / "shot.jpg").read_bytes(), PHOTO)

    def test_a_restore_refuses_when_only_a_data_dir_is_already_there(self):
        archive = Path(backup.create(self.data)["file"])
        target = self.fresh("partial-dir")
        (target / "logos").mkdir(mode=0o700)
        with self.assertRaises(backup.BackupError) as e:
            backup.restore(archive, target)
        self.assertIn("logos", str(e.exception))
        self.assertIn("--force", str(e.exception))

    def test_pending_uploads_belong_to_the_restored_ledger(self):
        from moneyhub_oss.config import Config
        from moneyhub_oss.intake import uploads
        from tests.test_file_upload import OFX
        (self.data / "bank.sqlite").unlink()
        first = uploads.receive(io.BytesIO(OFX), len(OFX), "early.ofx", None, self.data)
        (uploads.inbox(self.data) / "incomplete.part").write_bytes(b"unfinished")
        archive = Path(backup.create(self.data)["file"])
        later = uploads.receive(io.BytesIO(OFX), len(OFX), "late.ofx", None, self.data)
        for target in (self.fresh(), self.data):
            with self.subTest(target=target.name):
                result = backup.restore(archive, target, force=target == self.data)
                self.assertEqual(uploads.pending(target), [first])
                self.assertFalse((uploads.inbox(target) / "incomplete.part").exists())
                if target == self.data:
                    self.assertIn(later, uploads.pending(Path(result["moved_aside"])))
                cfg = Config(data_dir=target, bank_db=target / "bank.sqlite", no_auth=True, pin=None)
                self.assertEqual(uploads.run(cfg), {"files": 1})
                self.assertEqual(uploads.status(target, first)["status"], "loaded")
                self.assertIsNone(uploads.status(target, later))
                self.assertEqual(uploads.run(cfg), {"files": 0})

    def test_restore_of_a_backup_without_a_queue_isolates_later_work(self):
        from moneyhub_oss.intake import uploads
        archive = Path(backup.create(self.data)["file"])
        later = uploads.receive(io.BytesIO(b"foo"), 3, "late.csv", None, self.data)
        result = backup.restore(archive, self.data, force=True)
        self.assertEqual(uploads.pending(self.data), [])
        self.assertEqual(uploads.pending(Path(result["moved_aside"])), [later])

    def test_no_files_leaves_the_photos_out(self):
        archive = Path(backup.create(self.data, with_files=False)["file"])
        names = {e["name"] for e in backup.inspect(archive)["files"]}
        self.assertEqual(names, {"hub.sqlite", "bank.sqlite"})
        self.assertEqual(backup.restore(archive, self.fresh())["files"], 2)

    def test_limit_applies_before_publication_and_retention(self):
        from moneyhub_oss.config import Config
        archive = Path(backup.create(self.data, self.root / "verified")["file"])
        with tarfile.open(archive) as tar:
            size = tar.getmember("manifest.json").size
        out = self.data / "backups"
        out.mkdir()
        for day in range(1, 31):
            os.link(archive, out / f"moneyhub-202001{day:02d}T000000Z.tar.gz")
        previous = set(out.iterdir())
        cfg = Config(data_dir=self.data, no_auth=True, pin=None)
        with mock.patch.object(backup, "MAX_MANIFEST", size - 1):
            with self.assertRaisesRegex(backup.BackupError, "manifest is too large"):
                cli._backup_job(cfg)
            self.assertEqual(set(out.iterdir()), previous)
            with self.assertRaisesRegex(backup.BackupError, "manifest is too large"):
                backup.inspect(archive)
        with mock.patch.object(backup, "MAX_MANIFEST", size):
            accepted = Path(backup.create(self.data)["file"])
            self.assertTrue(backup.restore(accepted, self.fresh(), dry_run=True)["ok"])

    def test_restore_checks_space_before_replacing_files(self):
        archive = Path(backup.create(self.data)["file"])
        before = self.settings(self.data)
        with mock.patch.object(backup.shutil, "disk_usage", return_value=mock.Mock(free=1)):
            for dry in (True, False):
                with self.assertRaisesRegex(backup.BackupError, r"needs [0-9.]+ KB of temporary space.*1 byte free"):
                    backup.restore(archive, self.data, force=True, dry_run=dry)
        self.assertEqual(self.settings(self.data), before)
        self.assertFalse(list(self.data.glob("pre-restore-*")))

    def test_writer_checks_the_staged_archive_before_publication(self):
        with mock.patch.object(backup, "_sha", return_value="0" * 64):
            with self.assertRaisesRegex(backup.BackupError, "damaged"):
                backup.create(self.data)
        self.assertFalse(list((self.data / "backups").iterdir()))

    def test_snapshotting_a_live_wal_store_keeps_committed_rows(self):
        conn = hubdb.open_hub(self.data / "hub.sqlite")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        hubdb.set_setting(conn, "late", "yes")
        archive = Path(backup.create(self.data)["file"])
        conn.close()
        target = self.fresh()
        backup.restore(archive, target)
        conn = sqlite3.connect(target / "hub.sqlite")
        try:
            self.assertEqual(conn.execute("SELECT value FROM settings WHERE key='late'").fetchone()[0], "yes")
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_there_must_be_a_store_to_back_up(self):
        empty = self.fresh("empty")
        with self.assertRaises(backup.BackupError):
            backup.create(empty)


class DamagedArchives(Fixture):
    def rewrite(self, archive: Path, name: str, payload: bytes) -> Path:
        out = archive.parent / "tampered.tar.gz"
        with tarfile.open(archive, "r:gz") as src, tarfile.open(out, "w:gz") as dst:
            for member in src.getmembers():
                raw = payload if member.name == name else src.extractfile(member).read()
                info = tarfile.TarInfo(member.name)
                info.size = len(raw)
                info.mtime = 0
                dst.addfile(info, io.BytesIO(raw))
        return out

    def test_a_changed_byte_is_caught_by_the_manifest(self):
        archive = Path(backup.create(self.data)["file"])
        tampered = self.rewrite(archive, "hub.sqlite", b"SQLite format 3\x00not really")
        with self.assertRaises(backup.BackupError) as e:
            backup.restore(tampered, self.fresh())
        self.assertIn("does not match the manifest", str(e.exception))
        self.assertFalse((self.root / "fresh" / "hub.sqlite").exists())

    def test_a_manifest_that_names_a_path_outside_the_data_dir_is_refused(self):
        archive = self.root / "evil.tar.gz"
        payload = b"abc"
        manifest = {"format": 1, "files": [{"name": "../evil.txt", "bytes": 3, "sha256": hashlib.sha256(payload).hexdigest()}]}
        with tarfile.open(archive, "w:gz") as tar:
            for name, raw in (("../evil.txt", payload), (backup.MANIFEST, json.dumps(manifest).encode())):
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
        with self.assertRaises(backup.BackupError) as e:
            backup.restore(archive, self.fresh())
        self.assertIn("outside the data dir", str(e.exception))
        self.assertFalse((self.root / "evil.txt").exists())

    def test_a_manifest_that_is_not_a_moneyhub_one_is_refused(self):
        archive = self.root / "other.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            raw = json.dumps({"format": 99, "files": []}).encode()
            info = tarfile.TarInfo(backup.MANIFEST)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
        with self.assertRaises(backup.BackupError):
            backup.inspect(archive)
        plain = self.root / "plain.txt"
        plain.write_text("hello")
        with self.assertRaises(backup.BackupError):
            backup.inspect(plain)


class Commands(Fixture):
    def cli_run(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        env = {"MONEYHUB_DATA_DIR": str(self.data), "MONEYHUB_NO_AUTH": "1", "MONEYHUB_PIN": ""}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch("sys.stdout", out):
            code = cli.main(argv)
        return code, out.getvalue()

    def test_backup_then_restore_from_the_command_line(self):
        code, text = self.cli_run(["backup"])
        self.assertEqual(code, 0, text)
        self.assertIn("backup ", text)
        archive = Path(text.split()[1])
        self.assertTrue(archive.is_file())
        target = self.fresh("cli")
        code, text = self.cli_run(["restore", str(archive), "--dry-run"])
        self.assertEqual(code, 0, text)
        self.assertIn("dry run", text)
        self.assertFalse((target / "hub.sqlite").exists())
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(target)}, clear=False):
            out = io.StringIO()
            with mock.patch("sys.stdout", out):
                code = cli.main(["restore", str(archive)])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(self.settings(target), json.dumps({"cadence": "biweekly", "anchor": "2030-06-01"}))

    def test_reset_access_revokes_keys_and_returns_to_owner_setup(self):
        from moneyhub_oss import auth
        from moneyhub_oss.agents import tokens
        conn = hubdb.open_hub(self.data / "hub.sqlite")
        try:
            hubdb.set_setting(conn, auth.APP_PASSWORD_SETTING, "synthetic-verifier")
            key = tokens.issue(conn, "synthetic")
            conn.execute("INSERT INTO device_tokens(label,token_hash,created_at) VALUES('test','synthetic','now')")
            conn.execute("INSERT INTO push_subscriptions(endpoint,p256dh,auth,vapid_pub,created_at) VALUES('test','x','y','z','now')")
        finally:
            conn.close()
        (self.data / "session.key").write_bytes(b"x" * 32)
        archive = Path(backup.create(self.data)["file"])
        conn = hubdb.open_hub(self.data / "hub.sqlite")
        try:
            tokens.revoke(conn, key["id"])
            conn.execute("UPDATE device_tokens SET revoked_at='later'")
            conn.execute("DELETE FROM settings WHERE key=?", (auth.APP_PASSWORD_SETTING,))
            conn.execute("DELETE FROM push_subscriptions")
        finally:
            conn.close()
        old_code = auth.make_setup_code(self.data)
        argv = ["restore", str(archive), "--force", "--reset-access"]
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.data)}, clear=True), mock.patch("sys.stdout", io.StringIO()) as out:
            self.assertEqual(cli.main(argv), 0, out.getvalue())
            self.assertIn("setup code", out.getvalue())
            self.assertFalse(auth.check_setup_code(self.data, old_code))
            self.assertEqual(cli.main(["setup-code"]), 0, out.getvalue())
        self.assertFalse((self.data / "session.key").exists())
        conn = hubdb.open_hub(self.data / "hub.sqlite")
        try:
            self.assertIsNone(tokens.verify(conn, key["token"]))
            self.assertFalse(conn.execute("SELECT 1 FROM device_tokens WHERE revoked_at IS NULL").fetchall())
            self.assertFalse(conn.execute("SELECT 1 FROM push_subscriptions").fetchall())
            self.assertIsNone(hubdb.get_setting(conn, auth.APP_PASSWORD_SETTING))
        finally:
            conn.close()

    def test_a_missing_archive_stops_the_restore(self):
        code, text = self.cli_run(["restore", str(self.root / "nope.tar.gz")])
        self.assertEqual(code, 1)
        self.assertIn("STOP", text)

    def test_backup_out_can_point_somewhere_else(self):
        out = self.fresh("elsewhere")
        code, text = self.cli_run(["backup", "--out", str(out)])
        self.assertEqual(code, 0, text)
        self.assertEqual(len(list(out.iterdir())), 1)


class Retention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def touch(self, stamp: str) -> Path:
        p = self.out / f"moneyhub-{stamp}.tar.gz"
        p.write_bytes(b"x")
        return p

    def names(self) -> list[str]:
        return sorted(p.name for p in self.out.glob("moneyhub-*.tar.gz"))

    def test_daily_and_weekly_retention_keeps_the_newest_of_each_period(self):
        for stamp in ("20100104T000000Z", "20100105T000000Z", "20100111T000000Z", "20100111T120000Z",
                      "20100112T000000Z", "20100113T000000Z", "20100113T060000Z"):
            self.touch(stamp)
        got = backup.prune(self.out, daily=2, weekly=1)
        self.assertEqual(self.names(), ["moneyhub-20100112T000000Z.tar.gz", "moneyhub-20100113T060000Z.tar.gz"])
        self.assertEqual(len(got["kept"]), 2)
        self.assertEqual(len(got["removed"]), 5)

    def test_fewer_archives_than_the_limits_are_all_kept(self):
        for stamp in ("20100113T000000Z", "20100114T000000Z"):
            self.touch(stamp)
        got = backup.prune(self.out, daily=7, weekly=4)
        self.assertEqual(len(self.names()), 2)
        self.assertEqual(got["removed"], [])

    def test_a_clock_that_was_ahead_never_costs_a_new_backup(self):
        day = lambda n: 1_900_000_000 + n * 86400
        def add(at: int) -> Path:
            p = self.touch(datetime.fromtimestamp(at, timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
            os.utime(p, (at, at))
            return p
        for n in range(5, 45):
            add(day(n))
        made = []
        for n in range(80):
            made.append(add(day(n) - 3600))  # an hour earlier in the day than the one with the wrong date
            backup.prune(self.out, now=day(n) - 3590)
            self.assertEqual([p.name for p in made[-7:] if not p.exists()], [], f"day {n}")
        self.assertLessEqual(len(self.names()), 11, "the ones with a wrong date go in the end")

    def test_one_backup_by_a_clock_that_was_behind_costs_no_older_ones(self):
        day = lambda n: 1_900_000_000 + n * 86400
        def add(at: int) -> Path:
            p = self.touch(datetime.fromtimestamp(at, timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
            os.utime(p, (at, at))
            return p
        weekly, daily = [add(day(-10))], [add(day(n)) for n in range(7)]
        add(3600)  # a computer without a clock battery, before it gets the time
        backup.prune(self.out, now=3600)
        self.assertEqual([p.name for p in weekly + daily if not p.exists()], [])
        for n in range(7, 14):
            add(day(n))
            backup.prune(self.out, now=day(n))
        self.assertEqual([p.name for p in weekly if not p.exists()], [])
        self.assertTrue(any(p.exists() for p in daily))

    def test_a_non_archive_and_a_bad_stamp_are_left_alone(self):
        self.touch("20100113T000000Z")
        (self.out / "not-a-backup.txt").write_text("x")
        (self.out / "moneyhub-nonsense.tar.gz").write_bytes(b"x")
        backup.prune(self.out, daily=1, weekly=1)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()),
                         ["moneyhub-20100113T000000Z.tar.gz", "moneyhub-nonsense.tar.gz", "not-a-backup.txt"])


if __name__ == "__main__":
    unittest.main()
