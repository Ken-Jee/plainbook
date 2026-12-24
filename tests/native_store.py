"""What people keep when the program is stopped, a disk is full, or a deleted thing's id comes back.

Usage: native_store.py BINARY [--baseline tests/data/hub-0.1.1.sql] [--make MONEYHUB_0_1_1] [--kills N]
--make has the real 0.1.1 program write the baseline again. --kills stops the program N times during a file import.
"""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

BINARY, BASELINE, KILLS = None, Path(__file__).resolve().parent / "data/hub-0.1.1.sql", 0
DAY = "2030-06-15"
CSV = b"Date,Description,Amount\n" + b"".join(b"%d-%02d-%02d,SHOP %d,-%d.%02d\n" % (2028 + i % 2, i % 12 + 1, i % 28 + 1, i % 300, 5 + i % 90, i % 100)
                                             for i in range(6000))


class Server:
    def __init__(self, root, binary=None, **env):
        self.root, self.binary = Path(root), binary or BINARY
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        self.env.update(MONEYHUB_DATA_DIR=str(self.root / "hub"), MONEYHUB_BANK_DB=str(self.root / "bank.sqlite"), MONEYHUB_NO_AUTH="1",
                        MONEYHUB_TODAY=DAY, MONEYHUB_NOTIFIER="none", HOME=str(self.root), **env)

    def cli(self, *args):
        return subprocess.run([self.binary, *args], env=self.env, capture_output=True, text=True, timeout=60)

    def __enter__(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        with (self.root / "server.log").open("a") as log:
            self.proc = subprocess.Popen([self.binary, "serve", "--bind", "127.0.0.1", "--port", str(port)], env=self.env, stdout=log, stderr=log)
        for _ in range(200):
            try:
                self("GET", "/api/health")
                return self
            except OSError:
                if self.proc.poll() is not None:
                    raise AssertionError("the program did not start: " + (self.root / "server.log").read_text()[-300:]) from None
                time.sleep(.05)
        raise AssertionError("no answer")

    def __exit__(self, *_):
        self.proc.terminate()
        self.proc.wait(20)

    def __call__(self, method, path, body=None, raw=None):
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        kind = "text/csv" if raw is not None else "application/json"
        request = urllib.request.Request(self.base + path, method=method, data=data, headers={"Content-Type": kind, "Origin": self.base})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def ok(self, *args, **kw):
        status, body = self(*args, **kw)
        assert status in (200, 201), (args, status, body)
        return body


def bill(ask, label, day, cents):
    return ask.ok("POST", "/api/bills", {"label": label, "due_day": day, "amount_cents": cents})["id"]


def change(ask, bid, field, day, value=None):
    body = {"series_key": f"bill:{bid}", "field": field, "scope": "one", "from_date": day}
    return ask.ok("POST", "/api/series-rules", body if value is None else {**body, "value": value})


def planned(ask, label):
    """The next payment of one bill: {day: cents}."""
    rows = [b for b in ask.ok("GET", "/api/recurring")["upcoming"] if label in (b.get("label"), b.get("merchant"))]
    return {b["orig_date"]: abs(b.get("amount_cents") or b.get("typical_cents")) for b in rows}


def make(binary, out):
    """What a person did with 0.1.1: Daycare got the deleted gym's id, and the gym's skipped payment with it."""
    with tempfile.TemporaryDirectory() as tmp:
        with Server(tmp, binary) as ask:
            rent = bill(ask, "Rent", 1, 120000)
            change(ask, rent, "skip", "2030-07-01")
            folder = ask.ok("POST", "/api/feedback", {"target": "folder", "action": "create", "name": "Kids"})
            folder = folder.get("slug") or folder["folder"]["slug"]
            gym = bill(ask, "Old gym", 5, 4000)
            change(ask, gym, "skip", "2030-07-05")
            ask.ok("POST", "/api/feedback", {"target": "folder", "id": folder, "action": "add", "kind": "bill", "ref": str(gym)})
            ask.ok("DELETE", f"/api/bills/{gym}")
            time.sleep(1.1)
            daycare = bill(ask, "Daycare", 5, 40000)
            assert daycare == gym, "0.1.1 uses the id again"
            change(ask, daycare, "amount", "2030-08-05", 45000)
            assert planned(ask, "Daycare") == {"2030-08-05": 45000}, ("and the old skip hits the new bill", planned(ask, "Daycare"))
            last = bill(ask, "Last", 9, 900)
            change(ask, last, "skip", "2030-07-09")
            ask.ok("DELETE", f"/api/bills/{last}")
            for path, body in (("/api/goals", {"name": "Trip", "target_cents": 5000}), ("/api/rules", {"pattern": "gym", "category": "dining"}),
                               ("/api/manual-assets", {"name": "Car", "category": "Car", "balance_cents": 500000, "balance_as_of": DAY}),
                               ("/api/manual-debts", {"name": "Loan", "category": "Debt", "balance_cents": 100000, "balance_as_of": DAY})):
                ask.ok("POST", path, body)
        with closing(sqlite3.connect(Path(tmp) / "hub/hub.sqlite")) as db:
            skip = ("access_", "login_attempts", "agent_audit")
            lines = [line for line in db.iterdump() if not line.startswith(tuple(f'INSERT INTO "{name}' for name in skip))]
    out.write_text("\n".join(lines) + "\n")
    print("wrote", out)


class Store(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "hub").mkdir(mode=0o700)
        self.bank, self.hub = self.root / "bank.sqlite", self.root / "hub/hub.sqlite"

    def bank_file(self):
        done = Server(self.root).cli("fixture", str(self.bank), "--as-of", DAY)
        self.assertEqual(done.returncode, 0, done.stderr)

    def rows(self, path, sql):
        with closing(sqlite3.connect(path)) as db:
            return db.execute(sql).fetchall()

    def run_sql(self, script):
        with closing(sqlite3.connect(self.hub)) as db:
            db.executescript(script)

    def test_a_store_made_by_0_1_1_loses_only_what_a_deleted_bill_left(self):
        self.run_sql(BASELINE.read_text())
        tables = ("bills", "goals", "rules", "assets", "debts", "manual_valuations", "folders")
        before = {t: self.rows(self.hub, f"SELECT * FROM {t}") for t in tables}
        with Server(self.root) as ask:
            self.assertEqual({t: self.rows(self.hub, f"SELECT * FROM {t}") for t in tables}, before)
            daycare, rent = planned(ask, "Daycare"), planned(ask, "Rent")
            self.assertEqual((daycare, rent), ({"2030-07-05": 40000}, {"2030-08-01": 120000}))
            kept = [(r["series_key"], r["field"]) for r in ask.ok("GET", "/api/planner")["rules"] if not r["undone_at"]]
            self.assertEqual(sorted(kept), [("bill:1", "skip"), ("bill:2", "amount")])
            self.assertEqual(ask.ok("GET", "/api/planner")["unresolved_rules"], 0)
            self.assertEqual(self.rows(self.hub, "SELECT count(*) FROM folder_members WHERE kind='bill'"), [(0,)])
            self.assertGreater(bill(ask, "New", 9, 100), 3)
            self.assertIn("2030-07-09", planned(ask, "New"))
        with Server(self.root) as ask:
            self.assertEqual(ask("GET", "/api/home")[0], 200)

    def test_nothing_new_gets_a_deleted_ones_id(self):
        with Server(self.root) as ask:
            for path, body in (("/api/bills", {"label": "Gym", "due_day": 5, "amount_cents": 4000}), ("/api/goals", {"name": "Trip", "target_cents": 5000}),
                               ("/api/rules", {"pattern": "gym", "category": "dining"}),
                               ("/api/manual-assets", {"name": "Car", "category": "Car", "balance_cents": 5, "balance_as_of": DAY}),
                               ("/api/manual-debts", {"name": "Loan", "category": "Debt", "balance_cents": 5, "balance_as_of": DAY})):
                first = ask.ok("POST", path, body)["id"]
                if path == "/api/bills":
                    change(ask, first, "skip", "2030-07-05")
                ask.ok("DELETE", f"{path}/{first}")
                self.assertGreater(ask.ok("POST", path, body)["id"], first, path)
            self.assertIn("2030-07-05", planned(ask, "Gym"))
            self.assertEqual(ask.ok("GET", "/api/planner")["unresolved_rules"], 0)

    def cut_off(self):
        """The bank file as a kill in the middle of a write leaves it: half written, with its journal."""
        live = self.root / "live.sqlite"
        shutil.copy(self.bank, live)
        with closing(sqlite3.connect(live, isolation_level=None)) as db:
            db.execute("PRAGMA cache_size=2")
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE transactions SET amount_cents=1, name='half written, and longer than it was'")
            for end in ("", "-journal"):
                new = self.root / f"new{end}"
                shutil.copy(f"{live}{end}", new)
            os.replace(self.root / "new-journal", f"{self.bank}-journal")
            os.replace(self.root / "new", self.bank)

    def test_a_cut_off_bank_write_is_undone(self):
        self.bank_file()
        sql = "SELECT * FROM transactions ORDER BY transaction_id"
        saved = self.rows(self.bank, sql)
        with Server(self.root) as ask:
            want = ask.ok("GET", "/api/home")["safe"]
        self.cut_off()
        with Server(self.root) as ask:
            self.assertEqual(ask.ok("GET", "/api/home")["safe"], want)
            self.cut_off()
            self.assertEqual(ask.ok("GET", "/api/home")["safe"], want)
        self.assertEqual(self.rows(self.bank, sql), saved)

    def test_a_read_only_folder_or_a_missing_file_is_left_alone(self):
        self.bank_file()
        with Server(self.root) as ask:
            ask.ok("GET", "/api/home")
        self.cut_off()
        before = self.bank.read_bytes()
        self.bank.chmod(0o400)
        self.root.chmod(0o500)
        self.addCleanup(self.root.chmod, 0o700)
        with Server(self.root) as ask:
            self.assertEqual(ask("GET", "/api/home")[0], 500)
        self.assertEqual(self.bank.read_bytes(), before)
        self.root.chmod(0o700)
        self.bank.unlink()
        with Server(self.root) as ask:
            ask.ok("GET", "/api/home")
        self.assertFalse(self.bank.exists())

    def test_a_sync_after_a_cut_off_write_knows_its_bank(self):
        self.bank_file()
        with closing(sqlite3.connect(self.bank)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS source_settings(id TEXT PRIMARY KEY, kind TEXT NOT NULL, secret TEXT NOT NULL, updated_at TEXT NOT NULL)")
            db.execute("INSERT INTO source_settings VALUES('simplefin','simplefin','made up','2030-01-01')")
        self.cut_off()
        done = Server(self.root).cli("sync")
        self.assertNotIn("no bank source configured", done.stdout + done.stderr)
        self.assertIn("simplefin", done.stdout + done.stderr + str(self.rows(self.hub, "SELECT value FROM settings WHERE key='sync.source'")))

    def test_saves_in_several_steps_are_whole_or_not_at_all(self):
        self.bank_file()
        with Server(self.root) as ask:
            subs = [ask.ok("POST", "/api/bills", {"label": f"Sub {n}", "kind": "subscription", "cadence": "monthly", "next_date": "2030-07-05",
                                                  "amount_cents": 100})["id"] for n in range(3)]
            self.run_sql("UPDATE bills SET state='suggested'")
            ask.ok("POST", "/api/rules", {"pattern": "cafe", "category": "dining.coffee"})
            for event, table, method, path, body in (
                    ("INSERT", "budgets", "POST", "/api/plan/suggest", {}),
                    ("UPDATE", "taxonomy", "PATCH", "/api/taxonomy/dining", {"merge_into": "groceries"}),
                    ("UPDATE", "bills", "POST", "/api/subscriptions/confirm", {"items": [{"id": i, "ok": True} for i in subs]})):
                self.run_sql(f"CREATE TABLE seen(x); CREATE TRIGGER stop BEFORE {event} ON {table} WHEN (SELECT count(*) FROM seen)>=1 "
                             f"BEGIN SELECT RAISE(ABORT, 'stopped'); END; CREATE TRIGGER count AFTER {event} ON {table} BEGIN INSERT INTO seen VALUES(1); END")
                every = lambda: [self.rows(self.hub, f"SELECT * FROM {t} ORDER BY rowid") for t in ("budgets", "taxonomy", "bills", "rules", "merchants")]  # noqa: E731
                before = every()
                with self.subTest(path):
                    self.assertEqual(ask(method, path, body)[0], 500)
                    self.assertEqual(every(), before)
                self.run_sql("DROP TRIGGER stop; DROP TRIGGER count; DROP TABLE seen")
                self.assertEqual(ask(method, path, body)[0], 200)

    def test_an_undo_does_not_wipe_a_later_change(self):
        with Server(self.root) as ask:
            sub = {"kind": "subscription", "cadence": "monthly", "next_date": "2030-07-05", "amount_cents": 1000}
            bid = ask.ok("POST", "/api/bills", {"label": "Gym", **sub})["id"]
            self.run_sql("UPDATE bills SET state='suggested'")
            confirm = lambda items: ask("POST", "/api/subscriptions/confirm", {"items": items})  # noqa: E731
            undo = confirm([{"id": bid, "ok": True}])[1]["before"]
            self.assertEqual(confirm(undo)[0], 200)
            undo = confirm([{"id": bid, "ok": True}])[1]["before"]
            ask.ok("PATCH", f"/api/bills/{bid}", {"amount_cents": 1700})
            self.assertEqual(confirm(undo)[0], 409)
            self.assertEqual(self.rows(self.hub, f"SELECT state, amount_cents FROM bills WHERE id={bid}"), [("confirmed", 1700)])
            trial = ask.ok("POST", "/api/bills", {"label": "Trial", **sub, "trial": True, "trial_ends_on": "2030-07-05"})["id"]
            ask.ok("POST", f"/api/trials/{trial}", {"action": "cancelled"})
            ask.ok("POST", f"/api/trials/{trial}/undo")
            ask.ok("POST", f"/api/trials/{trial}", {"action": "cancelled"})
            ask.ok("PATCH", f"/api/bills/{trial}", {"ends_on": "2031-01-01"})
            self.assertEqual(ask("POST", f"/api/trials/{trial}/undo")[0], 409)
            self.assertEqual(self.rows(self.hub, f"SELECT trial_state, ends_on FROM bills WHERE id={trial}"), [("cancelled", "2031-01-01")])

    def test_an_empty_session_key_heals(self):
        with Server(self.root):
            pass
        key = self.root / "hub/session.key"
        key.write_bytes(b"")
        with Server(self.root):
            self.assertEqual(len(key.read_bytes()), 32)
        key.unlink()
        left = self.root / "hub/session.key.new"
        left.write_bytes(b"")
        left.chmod(0o644)
        with Server(self.root):
            self.assertEqual((key.stat().st_mode & 0o777, left.exists()), (0o600, False))

    def test_a_deleted_bill_does_not_block_the_undo_of_a_folder(self):
        with Server(self.root) as ask:
            folder = lambda **body: ask.ok("POST", "/api/feedback", {"target": "folder", **body})  # noqa: E731
            slug = folder(action="create", name="Nest")["folder"]["slug"]
            rent = bill(ask, "Rent", 5, 90000)
            folder(action="add", slug=slug, kind="bill", ref=str(rent))
            change = folder(action="add", slug=slug, kind="category", ref="groceries")["id"]
            ask.ok("DELETE", f"/api/bills/{rent}")
            ask.ok("POST", f"/api/feedback/{change}/undo")
            self.assertEqual([m["label"] for m in ask.ok("GET", f"/api/folders/{slug}")["members"]], [f"Bill {rent}"])

    def test_a_restore_right_after_a_cut_off_write(self):
        self.bank_file()
        with Server(self.root):
            pass
        sql = "SELECT * FROM transactions ORDER BY transaction_id"
        app, want = Server(self.root), self.rows(self.bank, sql)
        made = app.cli("backup", "--out", str(self.root / "saved"))
        saved = next((self.root / "saved").glob("*.tar.gz"), None)
        self.assertTrue(saved, made.stdout + made.stderr)
        self.cut_off()
        done = app.cli("restore", str(saved), "--force")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.rows(self.bank, sql), want)
        aside = next((self.root / "hub").glob("pre-restore-*"))
        self.assertEqual(self.rows(aside / "bank.sqlite", sql), want, "the data from before the restore is whole too")

    def test_kills_during_an_import(self):
        if not KILLS:
            self.skipTest("give --kills N")
        self.bank_file()
        first = self.root / "first"
        with Server(self.root) as ask:
            ask("GET", "/api/home")
            start = time.monotonic()
            ask.ok("POST", "/api/files/upload?name=x.csv&account=Test", raw=CSV)
            while not list((self.root / "hub/file-uploads").glob("*.result.json")):
                time.sleep(.01)
            whole = time.monotonic() - start
        full = self.rows(self.bank, "SELECT transaction_id, amount_cents FROM transactions ORDER BY 1")
        shutil.rmtree(self.root / "hub")
        self.bank_file()
        with Server(self.root):
            pass
        shutil.copytree(self.root / "hub", first / "hub")
        shutil.copy(self.bank, first)
        old = self.rows(self.bank, "SELECT transaction_id, amount_cents FROM transactions ORDER BY 1")
        self.assertGreater(len(full), len(old))
        pick, broken, hot, states = random.Random(5), 0, 0, {"before": 0, "after": 0}
        for _ in range(KILLS):
            root = self.root / "kill"
            shutil.rmtree(root, ignore_errors=True)
            shutil.copytree(first, root)
            with Server(root) as ask:
                ask("GET", "/api/home")
                start, wait = time.monotonic(), pick.random() * whole
                ask.ok("POST", "/api/files/upload?name=x.csv&account=Test", raw=CSV)
                time.sleep(max(0, wait - (time.monotonic() - start)))
                ask.proc.kill()
                ask.proc.wait()
            copy = root / "copy"
            copy.mkdir()
            for f in root.glob("bank.sqlite*"):
                shutil.copy(f, copy)
            with closing(sqlite3.connect(f"file:{copy / 'bank.sqlite'}?mode=ro", uri=True)) as db:
                try:
                    db.execute("SELECT 1 FROM items").fetchone()
                except sqlite3.OperationalError:
                    hot += 1
            committed = self.rows(copy / "bank.sqlite", "SELECT transaction_id, amount_cents FROM transactions ORDER BY 1")
            for waiting in (root / "hub/file-uploads").glob("*"):  # no second import: only what the kill left counts
                waiting.unlink()
            with Server(root) as ask:
                broken += ask("GET", "/api/home")[0] != 200
            now = self.rows(root / "bank.sqlite", "SELECT transaction_id, amount_cents FROM transactions ORDER BY 1")
            self.assertEqual(now, committed)
            states["after" if now == full else "before" if now == old else self.fail("a half import")] += 1
        print(f"kills {KILLS}, import takes {whole:.2f} s, journal left that stops a reader {hot}, app broken after restart {broken}, rows {states}")
        self.assertEqual(broken, 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--make")
    parser.add_argument("--kills", type=int, default=0)
    args, rest = parser.parse_known_args()
    BINARY, BASELINE, KILLS = str(Path(args.binary).resolve()), args.baseline, args.kills
    if args.make:
        make(str(Path(args.make).resolve()), args.baseline)
    else:
        unittest.main(argv=[sys.argv[0], *rest])
