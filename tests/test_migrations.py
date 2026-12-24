from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from moneyhub_oss import backup, cli, hubdb, migrations


class MigrationRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def v1(self) -> tuple[Path, sqlite3.Connection]:
        db = self.root / "hub" / "hub.sqlite"
        conn = migrations.open_store(db)
        migrations.apply(conn, target=1)
        stamp = "2030-01-01T00:00:00+00:00"
        conn.execute("INSERT INTO settings(key, value) VALUES('paydays', ?)", (json.dumps({"cadence": "monthly"}),))
        conn.execute("INSERT INTO merchants(merchant_key, label, category, updated_at) VALUES('corner', 'Corner shop', 'groceries', ?)", (stamp,))
        conn.execute("INSERT INTO budgets(category, month_from, amount_cents) VALUES('groceries', '2030-01', 40000)")
        return db, conn

    def test_budget_history_matches_the_native_upgrade(self):
        sql = Path(__file__).resolve().parents[1] / "rust/crates/hub-store/src/migrations/023.sql"
        self.assertEqual(migrations.BUDGET_HISTORY.strip(), sql.read_text().strip())
        self.assertTrue(sql.with_name("024.sql").read_text().endswith(migrations.IDS_LEFT.lstrip()))

    def test_budget_history_upgrade_keeps_zero_and_fractional_limits(self):
        db, conn = self.v1()
        migrations.apply(conn, target=15)
        conn.execute("INSERT INTO budgets VALUES('groceries', '2030-03', 12345, 1)")
        conn.execute("INSERT INTO budgets VALUES('groceries', '2030-07', 0, 0)")
        old = [tuple(r) for r in conn.execute("SELECT * FROM budgets ORDER BY month_from")]
        conn.close()
        conn = hubdb.open_hub(db)
        try:
            after = [tuple(r) for r in conn.execute("SELECT * FROM budget_versions ORDER BY month_from")]
            self.assertEqual(after, [(*row, 0) for row in old])
        finally:
            conn.close()

    def test_the_head_is_pinned_to_the_migrations_we_ship(self):
        self.assertEqual(hubdb.HEAD, 15)

    def test_a_fresh_store_reaches_the_head_and_stays_there(self):
        db = self.root / "hub" / "hub.sqlite"
        conn = hubdb.open_hub(db)
        try:
            self.assertEqual(migrations.applied(conn), list(range(1, migrations.HEAD + 1)))
            self.assertEqual(migrations.version(conn), migrations.HEAD)
            self.assertEqual(migrations.pending(conn), [])
            cols = [r[1] for r in conn.execute("PRAGMA table_info(login_attempts)")]
            self.assertEqual(cols, ["ip", "failures", "first_at", "last_at", "locked_until"])
            shape = [r[0] for r in conn.execute("SELECT name FROM sqlite_master ORDER BY name")]
        finally:
            conn.close()
        self.assertEqual(hubdb.migrate_only(db), list(range(1, migrations.HEAD + 1)))
        conn = sqlite3.connect(db)
        try:
            self.assertEqual([r[0] for r in conn.execute("SELECT name FROM sqlite_master ORDER BY name")], shape)
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        finally:
            conn.close()

    def test_upgrade_from_v1_keeps_every_row_and_adds_the_rest(self):
        db, conn = self.v1()
        cols = {"settings": "key, value", "merchants": "merchant_key, label, category, updated_at",
                "budgets": "category, month_from, amount_cents"}
        before = {t: hubdb.rows(conn, f"SELECT {c} FROM {t}") for t, c in cols.items()}
        self.assertEqual(migrations.version(conn), 1)
        ran = migrations.apply(conn)
        self.assertEqual(ran, list(range(2, migrations.HEAD + 1)))
        for table, c in cols.items():
            self.assertEqual(hubdb.rows(conn, f"SELECT {c} FROM {table}"), before[table], table)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"taxonomy", "bills", "receipts", "folders", "entries", "login_attempts"} <= tables)
        self.assertEqual(migrations.pending(conn), [])
        conn.close()

    def test_a_broken_migration_rolls_back_and_keeps_the_previous_version(self):
        db, conn = self.v1()
        broken = migrations.MIGRATIONS[:1] + [(2, "broken", "CREATE TABLE half( x INTEGER;\nCREATE TABLE other(y);")]
        with self.assertRaises(sqlite3.Error):
            migrations.apply(conn, migrations_list=broken)
        self.assertEqual(migrations.applied(conn), [1])
        self.assertEqual(conn.execute("SELECT count(*) FROM sqlite_master WHERE name IN ('half', 'other')").fetchone()[0], 0)
        self.assertEqual(hubdb.get_setting(conn, "paydays"), json.dumps({"cadence": "monthly"}))
        self.assertEqual(migrations.apply(conn), list(range(2, migrations.HEAD + 1)))
        conn.close()

    def test_a_store_written_by_a_newer_checkout_is_refused_not_downgraded(self):
        db = self.root / "hub" / "hub.sqlite"
        conn = hubdb.open_hub(db)
        conn.execute("INSERT INTO schema_migrations VALUES(?,?,?)", (migrations.HEAD + 1, "future", hubdb.now()))
        conn.close()
        with self.assertRaises(migrations.SchemaTooNew) as e:
            hubdb.open_hub(db)
        self.assertIn(f"v{migrations.HEAD + 1}", str(e.exception))
        self.assertIn(f"v{migrations.HEAD}", str(e.exception))

    def test_baseline_stamps_an_unversioned_store_and_the_runner_goes_on(self):
        db, conn = self.v1()
        conn.execute("DROP TABLE schema_migrations")
        conn.close()
        with self.assertRaises(migrations.MigrationError):
            hubdb.migrate_only(db)
        conn = migrations.open_store(db)
        try:
            self.assertEqual(migrations.baseline(conn), [1])
        finally:
            conn.close()
        conn = migrations.open_store(db)
        try:
            with self.assertRaises(migrations.MigrationError):
                migrations.baseline(conn)
        finally:
            conn.close()
        self.assertEqual(hubdb.migrate_only(db), list(range(1, migrations.HEAD + 1)))
        conn = sqlite3.connect(db)
        try:
            self.assertEqual(conn.execute("SELECT category FROM merchants").fetchone()[0], "groceries")
        finally:
            conn.close()

    def test_opening_an_old_store_backs_it_up_before_the_upgrade(self):
        db, conn = self.v1()
        conn.close()
        data = db.parent
        self.assertFalse((data / "backups").exists())
        conn = hubdb.open_hub(db)
        try:
            self.assertEqual(migrations.version(conn), migrations.HEAD)
        finally:
            conn.close()
        archives = list((data / "backups").glob("moneyhub-*.tar.gz"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(backup.inspect(archives[0])["schema"], 1)

    def test_an_upgrade_that_keeps_failing_makes_one_copy(self):
        db, conn = self.v1()
        conn.close()
        backups = db.parent / "backups"
        with mock.patch.object(migrations, "apply", side_effect=migrations.MigrationError("stopped")):
            for _ in range(3):
                with self.assertRaises(migrations.MigrationError):
                    hubdb.open_hub(db)
        self.assertEqual(len(list(backups.iterdir())), 1)
        hubdb.open_hub(db).close()
        hubdb.open_hub(db).close()
        self.assertEqual(len(list(backups.iterdir())), 1, "the same version makes no other")
        self.assertFalse((db.parent / "upgrade.json").exists())

    def test_another_program_version_saves_a_copy_and_only_three_stay(self):
        db, conn = self.v1()
        conn.close()
        hubdb.open_hub(db).close()
        for n in range(4):
            with mock.patch("moneyhub_oss.__version__", f"0.2.{n}"), mock.patch.object(backup, "_stamp", return_value=f"2030010{n + 1}T000000Z"):
                hubdb.open_hub(db).close()
        names = sorted(p.name for p in (db.parent / "backups").iterdir())
        self.assertEqual(names, [f"moneyhub-before-v0.2.{n}-2030010{n + 1}T000000Z.tar.gz" for n in (1, 2, 3)])

    def test_the_migrate_command_backs_up_before_it_upgrades(self):
        db, conn = self.v1()
        conn.close()
        data = db.parent
        env = {"MONEYHUB_DATA_DIR": str(data), "MONEYHUB_PIN": "", "MONEYHUB_NO_AUTH": "1"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out):
            self.assertEqual(cli.main(["migrate", "--status"]), 0)
            self.assertIn("pending v2", out.getvalue())
            self.assertFalse((data / "backups").exists(), "--status must not write anything")
            self.assertEqual(cli.main(["migrate"]), 0)
        archival = list((data / "backups").iterdir())
        self.assertEqual(len(archival), 1, "a migration that changes the schema takes a backup first")
        self.assertEqual(backup.inspect(archival[0])["schema"], 1)
        conn = sqlite3.connect(db)
        try:
            self.assertEqual(conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0], migrations.HEAD)
        finally:
            conn.close()
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out):
            self.assertEqual(cli.main(["migrate"]), 0)
        self.assertIn(f"already at v{migrations.HEAD}", out.getvalue())
        self.assertEqual(len(list((data / "backups").iterdir())), 1, "a no-op deploy takes no backup")

    def test_baseline_flag_on_a_missing_store_says_so(self):
        env = {"MONEYHUB_DATA_DIR": str(self.root / "hub"), "MONEYHUB_PIN": "", "MONEYHUB_NO_AUTH": "1"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), redirect_stdout(out):
            self.assertEqual(cli.main(["migrate", "--status"]), 0)
            self.assertIn("not found", out.getvalue())
            self.assertEqual(cli.main(["migrate", "--baseline"]), 1)
        self.assertFalse((self.root / "hub" / "hub.sqlite").exists())


def _open_and_close(path: str) -> str:
    try:
        hubdb.open_hub(Path(path)).close()
        return "ok"
    except Exception as e:
        return f"{type(e).__name__}: {e}"


class ConcurrentOpen(unittest.TestCase):
    def test_processes_opening_a_new_store_together_all_succeed(self):
        import multiprocessing
        ctx = multiprocessing.get_context("spawn")
        with tempfile.TemporaryDirectory() as d, ctx.Pool(3) as pool:
            for n in range(5):
                db = str(Path(d) / f"r{n}" / "hub.sqlite")
                self.assertEqual(pool.map(_open_and_close, [db] * 3), ["ok"] * 3)


if __name__ == "__main__":
    unittest.main()
