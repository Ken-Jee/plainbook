
import contextlib
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli
from moneyhub_oss.sources import crypto, store as bankstore


class BankKeyAndToken(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.root / "hub"),
                                                "HOME": self.tmp.name})
        self.env.start()
        for name in (crypto.KEY_NAME, crypto.KEY_NAME + "_FILE"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def run_cli(self, *argv, stdin=""):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch("sys.stdin", io.StringIO(stdin)):
            code = cli.main(list(argv))
        return code, out.getvalue()

    def key_file(self):
        path = self.root / "bank.key"
        code, out = self.run_cli("bank-key", "--out", str(path))
        self.assertEqual(code, 0, out)
        self.assertEqual(oct(stat.S_IMODE(path.stat().st_mode)), "0o600")
        return path, out

    def test_a_bank_key_is_written_once_and_never_echoed(self):
        path, out = self.key_file()
        self.assertNotIn(path.read_text().strip(), out)
        self.assertIn(crypto.TokenCipher.fingerprint(path.read_text().strip()), out)
        before = path.read_bytes()
        self.assertEqual(self.run_cli("bank-key", "--out", str(path))[0], 1)
        self.assertEqual(path.read_bytes(), before)

    def test_a_token_from_stdin_is_encrypted_in_the_bank_store(self):
        path, _ = self.key_file()
        os.environ[crypto.KEY_NAME] = path.read_text().strip()
        code, out = self.run_cli("bank-token", "--item", "item_synthetic_01", "--env", "sandbox",
                                 "--institution-name", "First Bank", stdin="access-sandbox-synthetic\n")
        self.assertEqual(code, 0, out)
        self.assertNotIn("access-sandbox-synthetic", out)
        st = bankstore.Store(self.root / "hub", name=bankstore.DB_NAME)
        try:
            blob = st.db.execute("SELECT token_item FROM items WHERE item_id='item_synthetic_01'").fetchone()[0]
        finally:
            st.close()
        self.assertTrue(blob.startswith(crypto.PREFIX))
        self.assertEqual(crypto.TokenCipher(path.read_text().strip()).decrypt(blob), "access-sandbox-synthetic")

    def test_a_token_without_a_key_or_on_empty_stdin_is_refused(self):
        code, out = self.run_cli("bank-token", "--item", "item_x", "--env", "sandbox",
                                 stdin="access-sandbox-synthetic\n")
        self.assertEqual(code, 1)
        self.assertIn("MONEYHUB_BANK_KEY", out)
        self.assertFalse((self.root / "hub" / bankstore.DB_NAME).exists())
        os.environ[crypto.KEY_NAME] = crypto.TokenCipher.generate_key()
        self.assertEqual(self.run_cli("bank-token", "--item", "item_x", "--env", "sandbox", stdin="\n")[0], 1)

    def test_bank_token_requires_an_env(self):
        with self.assertRaises(SystemExit):
            self.run_cli("bank-token", "--item", "item_x", stdin="access-sandbox-synthetic\n")

    def test_bank_token_records_the_env_and_refuses_a_different_one(self):
        path, _ = self.key_file()
        os.environ[crypto.KEY_NAME] = path.read_text().strip()
        code, out = self.run_cli("bank-token", "--item", "item_env", "--env", "sandbox",
                                 stdin="access-sandbox-synthetic\n")
        self.assertEqual(code, 0, out)
        self.assertIn("env sandbox", out)
        code, out = self.run_cli("bank-token", "--item", "item_env", "--env", "production",
                                 stdin="access-sandbox-synthetic\n")
        self.assertEqual(code, 1, out)
        self.assertIn("sandbox", out)
        st = bankstore.Store(self.root / "hub", name=bankstore.DB_NAME)
        try:
            env = st.db.execute("SELECT env FROM items WHERE item_id='item_env'").fetchone()[0]
        finally:
            st.close()
        self.assertEqual(env, "sandbox")

    def test_bank_token_reads_from_getpass_on_a_tty(self):
        path, _ = self.key_file()
        os.environ[crypto.KEY_NAME] = path.read_text().strip()
        out = io.StringIO()
        with mock.patch("sys.stdin") as stdin, mock.patch("getpass.getpass", return_value="access-sandbox-synthetic") as gp, \
                contextlib.redirect_stdout(out):
            stdin.isatty.return_value = True
            code = cli.main(["bank-token", "--item", "item_tty", "--env", "sandbox"])
        self.assertEqual(code, 0, out.getvalue())
        gp.assert_called_once_with("")

    def test_sync_watch_runs_the_scheduled_sync_on_its_own_state(self):
        from moneyhub_oss import scheduler

        class StopLoop(BaseException):
            pass

        def stop(_s):
            raise StopLoop

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ddir = root / "data"
            ddir.mkdir(mode=0o700)
            env = {"MONEYHUB_DATA_DIR": str(ddir), "HOME": str(root), "MONEYHUB_BANK_SOURCE": "file"}
            with mock.patch.dict(os.environ, env), \
                    mock.patch("signal.signal", lambda *a: None), \
                    mock.patch("time.sleep", stop), \
                    mock.patch("moneyhub_oss.cli._sync_job", return_value={"state": "ok"}) as job:
                with self.assertRaises(StopLoop), contextlib.redirect_stdout(io.StringIO()):
                    cli.main(["sync", "--watch"])
            job.assert_called_once()
            self.assertIn("sync", json.loads((ddir / cli.SYNC_STATE).read_text())["jobs"])
            self.assertFalse((ddir / scheduler.STATE).exists())

    def test_sync_watch_survives_a_failing_setup_tick(self):
        class StopLoop(BaseException):
            pass

        def stop(_s):
            raise StopLoop

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ddir = root / "data"
            ddir.mkdir(mode=0o700)
            out = io.StringIO()
            env = {"MONEYHUB_DATA_DIR": str(ddir), "HOME": str(root), "MONEYHUB_BANK_SOURCE": "file"}
            with mock.patch.dict(os.environ, env), \
                    mock.patch("signal.signal", lambda *a: None), \
                    mock.patch("time.sleep", stop), \
                    mock.patch("moneyhub_oss.sources.setup.Helper.tick", side_effect=OSError("link/ is jammed")), \
                    mock.patch("moneyhub_oss.cli._sync_job", return_value={"state": "ok"}) as job:
                with self.assertRaises(StopLoop), contextlib.redirect_stdout(out):
                    cli.main(["sync", "--watch"])
            job.assert_called_once()
            self.assertIn("setup: link/ is jammed", out.getvalue())

    def test_simplefin_syncs_every_four_hours(self):
        from moneyhub_oss.config import Config
        with tempfile.TemporaryDirectory() as d:
            for source, every in (("simplefin", 14400), ("plaid", 1800)):
                cfg = Config(data_dir=Path(d), bank_source=source)
                self.assertEqual([j.every for j in cli._sched_jobs(cfg, ["sync"])], [every])

    def test_sync_watch_does_not_block_on_the_link_worker(self):
        from moneyhub_oss import syncer
        from moneyhub_oss.sources import linkjob

        class StopLoop(Exception):
            pass

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            ddir = root / "data"
            ddir.mkdir(mode=0o700)
            (ddir / syncer.MARKER).write_text("x\n")
            link = ddir / "link"
            link.mkdir(mode=0o700)
            (link / linkjob.REQUEST).write_text("{}")
            entered = threading.Event()
            release = threading.Event()
            workers = []

            def blocking_once(self):
                workers.append(threading.current_thread())
                entered.set()
                release.wait(5)

            calls = []

            def sync_once(cfg):
                calls.append(1)
                if len(calls) > 1:
                    raise StopLoop

            def run_cli():
                try:
                    cli.main(["sync", "--watch"])
                except StopLoop:
                    pass

            env = {"MONEYHUB_DATA_DIR": str(ddir), "HOME": str(root)}
            with mock.patch.dict(os.environ, env), \
                    mock.patch("signal.signal", lambda *a: None), \
                    mock.patch.object(linkjob.LinkWorker, "once", blocking_once), \
                    mock.patch("moneyhub_oss.cli._sync_once", side_effect=sync_once):
                t = threading.Thread(target=run_cli, daemon=True)
                t.start()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and len(calls) < 2:
                    time.sleep(0.02)
                self.assertTrue(entered.is_set())
                self.assertGreaterEqual(len(calls), 2)
                release.set()
                t.join(5)
                for w in workers:
                    w.join(5)

    def test_the_link_command_is_quiet_when_the_web_asked_for_nothing(self):
        code, out = self.run_cli("link")
        self.assertEqual(code, 0, out)
        self.assertEqual(out.strip(), 'link {"handled": null}')


if __name__ == "__main__":
    unittest.main()
