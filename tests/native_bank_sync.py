"""The SimpleFIN and Plaid sync tests against the Rust sync, and Resync after a wrong clock. Usage: native_bank_sync.py BINARY (platform-pure sits beside it)"""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from moneyhub_oss.sources import crypto, net, plaid_source, simplefin  # noqa: E402
from tests import fakeplaid, test_sources_plaid, test_sources_simplefin  # noqa: E402

PURE = Path(sys.argv[1]).resolve().with_name("platform-pure")


@contextmanager
def serve(env):
    """The app on a free port."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = subprocess.Popen([sys.argv[1], "serve", "--bind", "127.0.0.1", "--port", str(port)], env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), 1).close()
                break
            except OSError:
                time.sleep(.1)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.terminate()
        server.wait(20)


def ask(url, method, path, body=None):
    data = json.dumps(body or {}).encode() if method == "POST" else None
    request = urllib.request.Request(url + path, data, {"Content-Type": "application/json", "Origin": url}, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            return answer.status, json.load(answer)
    except urllib.error.HTTPError as answer:
        return answer.code, json.load(answer)


class Failed(simplefin.SourceError, plaid_source.SourceError, net.NetError, crypto.TokenKeyMissing):
    pass


def sync(source, cfg, **env):
    call = json.dumps({"fn": "sync_source", "args": [source, str(cfg.bank_db)]})
    done = subprocess.run([PURE], input=call + "\n", capture_output=True, text=True, timeout=60, env={**os.environ, **env}, check=True)
    got = json.loads(done.stdout)
    if "error" in got:
        raise Failed(got["error"])
    return got["ok"]


class SimpleFin:
    def sync(self):
        return sync("simplefin", self.cfg)


class RealRules(SimpleFin, test_sources_simplefin.RealRules):
    pass


class Follow(test_sources_simplefin.Follow):
    def sync(self):
        env = {**os.environ, "MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.cfg.bank_db),
               "MONEYHUB_BANK_SOURCE": "simplefin", "MONEYHUB_NOTIFIER": "none"}
        self.hub("DELETE FROM settings WHERE key='sync.state'")
        subprocess.run([Path(sys.argv[1]).resolve(), "sync"], env=env, capture_output=True, text=True, timeout=60)
        got = json.loads(self.hub("SELECT value FROM settings WHERE key='sync.state'")[0][0])
        self.assertEqual(got["state"], "done", got["error"])
        return got


    def answer(self, body):
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env |= {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.cfg.bank_db), "MONEYHUB_NOTIFIER": "none",
                "MONEYHUB_NO_AUTH": "1", "MONEYHUB_RECEIPTS": "1"}
        with serve(env) as url:
            return ask(url, "POST", "/api/feedback", body)[0]


class ClaimOnce(SimpleFin, test_sources_simplefin.ClaimOnce):
    # These feed the Python reader directly; the Rust reader has its own in sync_responses.rs.
    test_incomplete_first_read_does_not_shorten_history = None
    test_a_list_left_out_is_an_empty_list = None
    test_incomplete_read_keeps_pending_balance_cursor_and_success = None


class PlaidSource:
    def sync(self, cfg):
        return sync("plaid", cfg, PLAID_ENV="sandbox", PLAID_CLIENT_ID=fakeplaid.CLIENT_ID, PLAID_SECRET=fakeplaid.SECRET,
                    MONEYHUB_BANK_KEY=test_sources_plaid.KEY)


class Plaid(test_sources_plaid.PlaidSync):
    # These replace parts of the Python client; plaid_source.rs has its own.
    test_incomplete_page_or_stalled_cursor_preserves_the_last_good_read = None
    test_missing_item_or_invalid_accounts_are_failed_runs = None
    test_an_empty_body_or_invalid_json_is_not_a_page = None
    test_page_and_time_limits_apply_across_the_whole_read = None
    test_a_bank_that_refuses_records_the_failure_and_syncs_nothing = None

    def setUp(self):
        super().setUp()
        self.src = PlaidSource()


class Resync(unittest.TestCase):
    def test_a_clock_that_was_ahead_does_not_block_the_button(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder) / "data"
            data.mkdir(mode=0o700)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("MONEYHUB_", "PLAID_"))}
            env |= {"MONEYHUB_DATA_DIR": str(data), "MONEYHUB_BANK_DB": str(data / "bank.sqlite"), "MONEYHUB_NO_AUTH": "1",
                    "MONEYHUB_NOTIFIER": "none", "MONEYHUB_BANK_SOURCE": "simplefin", "HOME": folder}
            subprocess.run([sys.argv[1], "fixture", env["MONEYHUB_BANK_DB"]], env=env, check=True, stdout=subprocess.DEVNULL)
            with serve(env) as url:
                self.assertFalse(ask(url, "GET", "/api/sync")[1]["cooldown"])
                recent = datetime.now(timezone.utc).isoformat(timespec="seconds")
                for saved, accepted in (({"state": "done", "finished_at": recent}, False),
                                        ({"state": "done", "finished_at": "2099-01-01T00:00:00+00:00"}, True),
                                        ({"state": "syncing", "requested_at": recent}, False),
                                        ({"state": "syncing", "requested_at": "2099-01-01T00:00:00+00:00"}, True)):
                    with self.subTest(saved=saved):
                        with closing(sqlite3.connect(data / "hub.sqlite")) as db, db:
                            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('sync.state',?)", (json.dumps(saved),))
                        self.assertEqual(ask(url, "GET", "/api/sync")[1]["cooldown"], saved["state"] == "done" and not accepted)
                        self.assertEqual(ask(url, "POST", "/api/sync")[1]["accepted"], accepted)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0], *sys.argv[2:]])
