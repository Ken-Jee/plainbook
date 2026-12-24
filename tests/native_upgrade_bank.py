"""A bank database made by the 0.1.1 program, opened and synced by this one: no row is lost or counted twice.

Usage: native_upgrade_bank.py BINARY [--baseline tests/data/bank-0.1.1.sql] [--make MONEYHUB_0_1_1]
--make runs the real 0.1.1 program against fake banks and writes the baseline again. Dates are stored as days ago.
"""
import argparse
from contextlib import closing
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from moneyhub_oss.sources import crypto, net, plaid  # noqa: E402
from tests import fakeplaid  # noqa: E402
from tests.test_sources_simplefin import RuleBridge, charge, day  # noqa: E402

BINARY = BASELINE = None
KEY = crypto.TokenCipher.generate_key()
CSV = "date,description,amount\n2026-03-01,Paper statement,-5.00\n2026-03-02,Second line,-6.00\n"
POSTED = [charge("today", 0), charge("spring", 200), charge("two years", 720), charge("before", 800)]
CARD = [charge("b", 1), charge("card hold", 3, "-12.00", pending=True)]
CLOSED = [charge("closed", 60), charge("closed hold", 50, "-3.00", pending=True)]


def names(*lists):
    return sorted(t["id"] for txns in lists for t in txns)


class OldBridge(RuleBridge):
    """0.1.1 sends dates the published rules don't allow, so this bridge does not look at them."""
    def answer(self, query):
        conns = [{"conn_id": c, "name": f"Bank {c}"} for c in sorted({c for c, _ in self.accounts})]
        accounts = [{"id": i, "conn_id": c, "name": i, "currency": "USD", "balance": self.balance,
                     "balance-date": self.balance_date, "transactions": txns} for (c, i), txns in self.accounts.items()]
        return 200, json.dumps({"connections": conns, "accounts": accounts})


class Upgrade(unittest.TestCase):
    maxDiff = None

    def start(self, bridge):
        self.bridge = bridge.start()
        self.addCleanup(bridge.stop)
        bridge.balance, bridge.balance_date = "100.00", day(0)
        bridge.access = f"http://demo:synthetic-bridge-password@127.0.0.1:{bridge.server.server_address[1]}/bridge/demo"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.bank = self.root / "data" / "bank.sqlite"
        self.bank.parent.mkdir(mode=0o700)
        (self.root / "bank.csv").write_text(CSV)
        self.plaid = fakeplaid.FakePlaid().start()
        self.addCleanup(self.plaid.stop)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("MONEYHUB_", "PLAID_"))}
        self.env |= {"MONEYHUB_DATA_DIR": str(self.bank.parent), "MONEYHUB_BANK_DB": str(self.bank), "HOME": str(self.root),
                     "MONEYHUB_NOTIFIER": "none", crypto.KEY_NAME: KEY, net.LOOPBACK_TEST_FLAG: "1", net.TEST_URL_ENV: self.plaid.url,
                     "MONEYHUB_IMPORT_FILE": str(self.root / "bank.csv"), "MONEYHUB_IMPORT_ACCOUNT": "Paper account",
                     "PLAID_ENV": "sandbox", "PLAID_CLIENT_ID": fakeplaid.CLIENT_ID, "PLAID_SECRET": fakeplaid.SECRET}

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.bank)) as db, db:
            return db.execute(query, args).fetchall()

    def sync(self, source, binary=None, **env):
        hub = self.bank.with_name("hub.sqlite")
        if hub.exists():
            with closing(sqlite3.connect(hub)) as db, db:
                db.execute("DELETE FROM settings WHERE key='sync.state'")  # skips the ten minute wait
        done = subprocess.run([binary or BINARY, "sync"], env=self.env | {"MONEYHUB_BANK_SOURCE": source} | env,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def make(self, old):
        self.start(OldBridge())
        # Two holds are 40 and 30 days old. One posts under a new id, one is cancelled: 0.1.1 keeps both.
        holds = [charge("old hold", 40, "-80.00", pending=True), charge("cancelled", 30, "-9.00", pending=True)]
        same = charge("same id", 2, "-4.00", pending=True)
        self.bridge.accounts = {("1", "checking"): [*POSTED, *holds, same], ("2", "card"): CARD, ("3", "closed"): CLOSED}
        self.sync("simplefin", old, MONEYHUB_SIMPLEFIN_ACCESS_URL=self.bridge.access)
        self.bridge.accounts[("1", "checking")] = [*POSTED, charge("old hold posted", 1, "-80.00"), same]
        self.sync("simplefin", old, MONEYHUB_SIMPLEFIN_ACCESS_URL=self.bridge.access)
        self.sync("file", old)
        self.plaid.add(4)
        self.plaid.add(1, pending=True)
        client = plaid.Plaid("sandbox", fakeplaid.CLIENT_ID, fakeplaid.SECRET)
        with mock.patch.dict(os.environ, self.env):
            token, item = client.exchange(client.sandbox_public_token("ins_109508"))
        self.sql("INSERT INTO items(item_id,env,token_item) VALUES(?,'sandbox',?)", (item, crypto.TokenCipher(KEY).encrypt(token)))
        self.sync("plaid", old)
        self.sql("UPDATE items SET token_item='x'")
        with closing(sqlite3.connect(self.bank)) as db:
            lines = [re.sub(r"'(\d{4}-\d\d-\d\d)(?=[T'])", lambda m: f"'@{(date.today() - date.fromisoformat(m[1])).days}@", line)
                     for line in db.iterdump()]
        Path(BASELINE).write_text("-- Made by the 0.1.1 program with made-up data: tests/native_upgrade_bank.py --make\n" + "\n".join(lines) + "\n")

    def load(self):
        text = re.sub(r"'@(-?\d+)@", lambda m: f"'{date.today() - timedelta(days=int(m[1]))}", Path(BASELINE).read_text())
        with closing(sqlite3.connect(self.bank)) as db:
            db.executescript(text)
            db.execute("UPDATE items SET token_item=? WHERE env='simplefin'", (crypto.TokenCipher(KEY).encrypt(self.bridge.access),))
            db.commit()

    def test_no_row_is_lost_or_doubled(self):
        self.start(RuleBridge())
        self.load()
        self.assertNotIn("listed_to", [r[1] for r in self.sql("PRAGMA table_info(accounts)")])
        rows = lambda where: self.sql(f"SELECT * FROM transactions WHERE {where} ORDER BY transaction_id")
        held = lambda: sorted(r[0].split(":", 1)[1] for r in self.sql("SELECT transaction_id FROM transactions WHERE item_id LIKE 'sfn_%'"))
        others, closed = rows("item_id NOT LIKE 'sfn_%'"), rows("account_id='closed'")
        self.assertEqual((len(others), len(closed)), (7, 2))
        same = charge("same id", 2, "-4.00")
        checking = [*POSTED, charge("old hold posted", 1, "-80.00"), same]
        left = [charge("old hold", 40), charge("cancelled", 30)]
        self.assertEqual(held(), names(checking, left, CARD, CLOSED), "0.1.1 counts the old hold twice")

        # First with an error at one bank: nothing of it goes.
        self.bridge.accounts = {("1", "checking"): checking, ("2", "card"): []}
        self.bridge.errlist = [{"code": "con.auth", "conn_id": "2", "msg": "Sign in again"}]
        self.sync("simplefin")
        self.assertEqual(held(), names(checking, CARD, CLOSED))
        self.bridge.errlist, self.bridge.accounts[("2", "card")] = [], CARD
        for _ in range(3):
            self.sync("simplefin")
            self.assertEqual(held(), names(checking, CARD, CLOSED))
        self.assertEqual(self.sql("SELECT sum(amount_cents) FROM transactions WHERE account_id='checking'"), [(4 * 1000 + 8000 + 400,)])
        self.assertEqual(self.sql("SELECT account_id,date FROM transactions WHERE pending=1 AND item_id LIKE 'sfn_%' ORDER BY 1"),
                         [("card", str(date.today() - timedelta(days=3))), ("closed", str(date.today() - timedelta(days=50)))])
        self.assertEqual((rows("item_id NOT LIKE 'sfn_%'"), rows("account_id='closed'")), (others, closed))
        self.assertEqual(self.sql("SELECT added,modified,removed FROM sync_runs ORDER BY id DESC LIMIT 1"), [(0, 0, 0)])
        self.assertEqual(self.sql("PRAGMA foreign_key_check") + self.sql("PRAGMA integrity_check"), [("ok",)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("--baseline", default=str(Path(__file__).parent / "data/bank-0.1.1.sql"))
    parser.add_argument("--make", metavar="MONEYHUB_0_1_1")
    args = parser.parse_args()
    BINARY, BASELINE = str(Path(args.binary).resolve()), args.baseline
    if args.make:
        case = Upgrade()
        case.setUp()
        try:
            case.make(str(Path(args.make).resolve()))
        finally:
            case.doCleanups()
    unittest.main(argv=sys.argv[:1])
