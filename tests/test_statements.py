from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, engine, fixture, hubdb, notify, statements, syncer
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.receipts import store as rstore

AS_OF = date(2030, 6, 20)
BRIGHT, LAKE, FIBER, MYSTERY = "brightwater-q7z2", "lakeside-m4k9", "fiberline-x2p8", "zephyr-w3n6"


def stmt(key: str, label: str, sdate: str, due: str | None = None, amount: int | None = None, prior: int | None = None,
         period: str | None = None, **extra) -> dict:
    ref = hashlib.sha256(f"{key}|{sdate}|{due}|{amount}".encode()).hexdigest()[:32]
    return {"v": 1, "ref_hash": ref, "biller_key": key, "label": label, "statement_date": sdate, "amount_cents": amount,
            "due_date": due, "period_end": period, "prior_paid_cents": prior, "amount_known": amount is not None,
            **extra}


def write(path: Path, lines: list, mode: int = 0o600) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    path.write_text("".join((x if isinstance(x, str) else json.dumps(x)) + "\n" for x in lines))
    os.chmod(path, mode)
    return path


SPOOL = [
    stmt(BRIGHT, "Brightwater Co-op", "2030-06-01", due="2030-06-21", amount=13107, period="2030-05-28"),
    stmt(LAKE, "Lakeside Gas", "2030-05-20", due="2030-06-15", amount=4012),
    stmt(LAKE, "Lakeside Gas", "2030-06-18", due="2030-07-15", amount=4480, prior=4012),
    stmt(FIBER, "Fiberline", "2030-06-10"),
]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        fixture.build(cls.root / "money.sqlite", AS_OF)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        self.dir = Path(tempfile.mkdtemp(dir=self.root))
        self.cfg = Config(bank_db=self.root / "money.sqlite", data_dir=self.dir / "hub",
                          pin=None, no_auth=True, bind="127.0.0.1", port=0,
                          link_helper_env="0", statements=self.dir / "spool" / "bill-statements.jsonl", notifier="webpush")
        self.hub = Hub(self.cfg)

    def tearDown(self):
        self.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)

    def spool(self, lines=SPOOL) -> Path:
        return write(self.cfg.statements, lines)

    def imp(self, lines=SPOOL, **kw) -> dict:
        r = statements.import_file(self.hub.hub, self.spool(lines), **kw)
        self.hub._bump()
        return r

    def bill(self, **kw) -> dict:
        return self.hub.add_bill(kw)

    def bills(self) -> dict:
        return {b["label"]: b for b in self.hub.data()["bills"]["bills"]}

    def items(self) -> dict:
        return {i["key"]: i for i in self.hub.checks()["items"] if i["kind"] == "statement"}

    def fb(self, **body):
        return self.hub.handle("POST", "/api/feedback", {}, body)

    def recon(self) -> dict:
        return {c["id"]: c for c in self.hub.data()["reconcile"]["checks"]}

    def series(self, merchant: str) -> dict:
        return next(r for r in self.hub.data()["recurring"] if r["merchant"] == merchant)


class Migration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    @staticmethod
    def schema(db: Path) -> list:
        c = sqlite3.connect(db)
        try:
            return sorted(c.execute("SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall())
        finally:
            c.close()

    def v6_store(self) -> Path:
        db = self.root / "live" / "hub.sqlite"
        with mock.patch.object(hubdb, "MIGRATIONS", hubdb.MIGRATIONS[:6]):
            conn = hubdb.open_hub(db)
        stamp = hubdb.now()
        conn.execute("INSERT INTO bills(label, due_day, amount_cents, paid_from, source, created_at, updated_at) VALUES(?,?,?,?,?,?,?)",
                     ("Lakeside Gas", 15, 4000, "elsewhere", "list", stamp, stamp))
        conn.execute("INSERT INTO check_marks(key, action, updated_at) VALUES('bill:1', 'elsewhere', ?)", (stamp,))
        conn.close()
        return db

    def test_7_applies_to_a_copy_of_a_v6_store_keeps_its_rows_and_reruns_as_a_no_op(self):
        live = self.v6_store()
        copy = self.root / "copy" / "hub.sqlite"
        copy.parent.mkdir(mode=0o700)
        shutil.copy2(live, copy)
        before = self.schema(live)
        conn = sqlite3.connect(copy)
        self.assertEqual(rstore.schema_version(conn), 6)
        bills_before = [tuple(r) for r in conn.execute("SELECT * FROM bills")]
        conn.close()
        self.assertEqual(hubdb.migrate_only(copy), list(range(1, hubdb.HEAD + 1)))
        conn = sqlite3.connect(copy)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM bills")]
        later = ("statement_key", "kind", "cadence", "next_date", "ends_on", "tags", "state", "match_key", "basis", "price_source", "confirmed_at", "trial_state", "trial_ends_on", "trial_undo")
        self.assertEqual([tuple(r[k] for k in r if k not in later) for r in rows], bills_before)
        self.assertEqual({r["state"] for r in rows}, {"confirmed"})
        self.assertEqual({r["statement_key"] for r in rows}, {None})
        cols = [r[1] for r in conn.execute("PRAGMA table_info(bill_statements)")]
        self.assertEqual(cols, ["id", "biller_key", "label", "statement_date", "period_end", "amount_cents", "due_date",
                                "prior_paid_cents", "ref_hash", "imported_at"])
        self.assertEqual(conn.execute("SELECT count(*) FROM bill_statements").fetchone()[0], 0)
        self.assertEqual(conn.execute("SELECT action FROM check_marks").fetchone()[0], "elsewhere")
        conn.close()
        shape = self.schema(copy)
        self.assertEqual(hubdb.migrate_only(copy), list(range(1, hubdb.HEAD + 1)))
        self.assertEqual(self.schema(copy), shape)
        self.assertEqual(self.schema(live), before)
        fixture.build(self.root / "money.sqlite", AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        hub = Hub(Config(bank_db=self.root / "money.sqlite", data_dir=copy.parent, pin=None, no_auth=True,
                         port=0, link_helper_env="0"))
        try:
            self.assertTrue(hub.data()["reconcile"]["ok"])
            self.assertEqual([b["label"] for b in hub.data()["bills"]["bills"]], ["Lakeside Gas"])
        finally:
            hub.close()

    def test_import_needs_a_migrated_store_and_never_migrates_one(self):
        db = self.v6_store()
        shape = self.schema(db)
        for ro in (True, False):
            with self.assertRaises(statements.StoreTooOld) as e:
                statements.open_store(db, readonly=ro)
            self.assertIn("schema v6, statements need v7", str(e.exception))
        self.assertEqual(self.schema(db), shape)
        with self.assertRaises(statements.StoreTooOld):
            statements.open_store(self.root / "none" / "hub.sqlite")
        self.assertFalse((self.root / "none").exists())


class Import(Base):
    def count(self) -> int:
        return self.hub.hub.execute("SELECT count(*) FROM bill_statements").fetchone()[0]

    def test_idempotent_on_ref_hash(self):
        r = self.imp([SPOOL[0], SPOOL[0]])
        self.assertEqual((r["imported"], r["already"], r["new_billers"]), (1, 1, 1))
        self.hub.hub.execute("DELETE FROM bill_statements")
        r = self.imp()
        self.assertEqual(r, {"file": "ok", "lines": 4, "imported": 4, "already": 0, "malformed": 0, "new_billers": 3, "dry_run": False})
        r = self.imp()
        self.assertEqual((r["imported"], r["already"], r["new_billers"]), (0, 4, 0))
        self.assertEqual(self.count(), 4)
        r = self.imp(SPOOL + [SPOOL[0], stmt(BRIGHT, "Brightwater Co-op", "2030-07-01", due="2030-07-21", amount=12000, prior=13107)])
        self.assertEqual((r["imported"], r["already"], r["new_billers"]), (1, 5, 0))
        self.assertEqual(self.count(), 5)
        row = dict(self.hub.hub.execute("SELECT * FROM bill_statements WHERE due_date='2030-07-15'").fetchone())
        self.assertEqual({k: row[k] for k in ("biller_key", "label", "statement_date", "amount_cents", "prior_paid_cents", "period_end")},
                         {"biller_key": LAKE, "label": "Lakeside Gas", "statement_date": "2030-06-18", "amount_cents": 4480,
                          "prior_paid_cents": 4012, "period_end": None})

    def test_a_file_that_is_not_0600_is_refused_whole(self):
        for mode in (0o644, 0o640, 0o400, 0o660, 0o700):
            write(self.cfg.statements, SPOOL, mode)
            r = statements.import_file(self.hub.hub, self.cfg.statements)
            self.assertEqual((r["file"], r["reason"], r["imported"]), ("refused", "mode is not 0600", 0), oct(mode))
        self.assertEqual(self.count(), 0)

    def test_a_symlink_or_a_directory_is_refused(self):
        real = write(self.dir / "real.jsonl", SPOOL)
        link = self.dir / "link.jsonl"
        link.symlink_to(real)
        self.assertEqual(statements.import_file(self.hub.hub, link)["reason"], "not a regular file")
        d = self.dir / "adir"
        d.mkdir()
        self.assertEqual(statements.import_file(self.hub.hub, d)["file"], "refused")
        self.assertEqual(self.count(), 0)

    def test_over_5_mb_is_refused(self):
        pad = json.dumps({"pad": "x" * 1000})
        lines = SPOOL + [pad] * (statements.MAX_BYTES // len(pad) + 2)
        r = self.imp(lines)
        self.assertEqual((r["file"], r["reason"]), ("refused", "over 5 MB"))
        self.assertEqual(self.count(), 0)
        p = self.spool()
        real = os.fstat

        def small(fd):
            st = real(fd)
            return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid, st.st_gid, 0, *st[7:10]))
        with mock.patch("moneyhub_oss.statements.MAX_BYTES", p.stat().st_size - 1), mock.patch("moneyhub_oss.statements.os.fstat", small):
            self.assertEqual(statements.import_file(self.hub.hub, p)["reason"], "over 5 MB")
        self.assertEqual(self.count(), 0)

    def test_an_unknown_schema_version_refuses_the_whole_file(self):
        for v in (2, 0, 99):
            r = self.imp(SPOOL + [stmt(MYSTERY, "Zephyr Phone", "2030-06-02", due="2030-06-25", amount=5500, v=v)])
            self.assertEqual((r["file"], r["reason"], r["imported"]), ("refused", "unknown schema version", 0))
        self.assertEqual(self.count(), 0)

    def test_a_missing_or_non_integer_schema_version_refuses_the_whole_file(self):
        good = stmt(MYSTERY, "Zephyr Phone", "2030-06-02", due="2030-06-25", amount=5500)
        shapes = {"absent": {k: v for k, v in good.items() if k != "v"}, "string": {**good, "v": "1"}, "float": {**good, "v": 1.0},
                  "true": {**good, "v": True}, "null": {**good, "v": None}, "array": "[1, 2]", "number": "42", "text": '"text"'}
        for name, line in shapes.items():
            for lines in (SPOOL + [line], [line] + SPOOL):
                r = self.imp(lines)
                self.assertEqual((r["file"], r.get("reason"), r["imported"], r["malformed"]), ("refused", "unknown schema version", 0, 0), name)
                self.assertEqual(self.count(), 0, name)
                r = self.imp(lines, dry_run=True)
                self.assertEqual((r["file"], r["imported"]), ("refused", 0), name)
        r = self.imp(SPOOL + ["{not json"])
        self.assertEqual((r["file"], r["malformed"], r["imported"]), ("ok", 1, 4))

    def test_malformed_lines_are_counted_and_skipped(self):
        good = stmt(MYSTERY, "Zephyr Phone", "2030-06-02", due="2030-06-25", amount=5500)
        bad = [
            "{not json", b"\xff\xfe".decode("latin-1"), "{\"v\": 1",
            {**good, "ref_hash": "A" * 32}, {**good, "ref_hash": "a" * 31}, {k: v for k, v in good.items() if k != "ref_hash"},
            {**good, "biller_key": "Has Space"}, {**good, "biller_key": ""}, {**good, "biller_key": "x" * 65},
            {**good, "label": ""}, {**good, "label": "x" * 61}, {**good, "label": "bad\x07bell"}, {**good, "label": 7},
            {**good, "amount_cents": True}, {**good, "amount_cents": 12.5}, {**good, "amount_cents": "5500"},
            {**good, "amount_cents": 10**10}, {**good, "amount_known": False}, {**good, "amount_known": "yes"},
            {**good, "prior_paid_cents": -1}, {**good, "due_date": "2030-02-30"}, {**good, "due_date": "06/25/2030"},
            {**good, "statement_date": None}, {**good, "period_end": "2030-6-1"},
        ]
        bad = [{**b, "ref_hash": hashlib.md5(str(i).encode()).hexdigest()} if isinstance(b, dict) and "ref_hash" in b
               and b["ref_hash"] == good["ref_hash"] else b for i, b in enumerate(bad)]
        r = self.imp(bad + [good, ""])
        self.assertEqual((r["file"], r["lines"], r["malformed"], r["imported"]), ("ok", len(bad) + 1, len(bad), 1))
        self.assertEqual(self.count(), 1)

    def test_a_missing_file_is_one_counted_reason(self):
        r = statements.import_file(self.hub.hub, self.dir / "nope" / "bill-statements.jsonl")
        self.assertEqual(r, {"file": "missing", "lines": 0, "imported": 0, "already": 0, "malformed": 0, "new_billers": 0, "dry_run": False})

    def test_the_dry_run_writes_nothing(self):
        self.spool()
        db = self.cfg.hub_db
        conn = statements.open_store(db, readonly=True)
        try:
            r = statements.import_file(conn, self.cfg.statements, dry_run=True)
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO settings VALUES('x', 'y')")
        finally:
            conn.close()
        self.assertEqual((r["imported"], r["dry_run"]), (4, True))
        self.assertEqual(self.count(), 0)

    def env(self) -> dict:
        return {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.cfg.bank_db), "MONEYHUB_STATEMENTS": str(self.cfg.statements)}

    def cli(self, *args) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env()), contextlib.redirect_stdout(out):
            try:
                code = cli.main(["import-statements", *args])
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
                out.write(str(e))
        return code, out.getvalue()

    def test_the_command_prints_counts_only(self):
        self.spool()
        code, text = self.cli("--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(self.count(), 0)
        code, text = self.cli(str(self.cfg.statements))
        self.assertEqual(code, 0)
        self.assertRegex(text.strip(), r'^import-statements \{("[a-z_]+": (\d+|"ok"|true|false)(, )?)+\}$')
        self.assertEqual(self.count(), 4)
        code, text2 = self.cli()
        self.assertIn('"already": 4', text2)
        os.chmod(self.cfg.statements, 0o644)
        code, text3 = self.cli()
        self.assertEqual(code, 2)
        self.assertIn('"reason": "mode is not 0600"', text3)
        self.cfg.statements.unlink()
        self.assertEqual(self.cli()[0], 0)
        assert_no_leak(self, text + text2 + text3)


def assert_no_leak(t: unittest.TestCase, text: str) -> None:
    for s in SPOOL:
        for v in (s["biller_key"], s["label"], s["ref_hash"], s["statement_date"], s["due_date"], s["biller_key"].split("-")[0]):
            if v:
                t.assertNotIn(str(v), text)
        for v in (s["amount_cents"], s["prior_paid_cents"]):
            if v is not None:
                t.assertNotIn(str(v), text)
                t.assertNotIn(f"{v / 100:.2f}", text)
    t.assertNotIn("Brightwater", text)


class Sync(Base):
    class Src:
        name = "fake"

        def __init__(self, fail=False):
            self.fail = fail

        def sync(self, cfg):
            if self.fail:
                raise RuntimeError("bank down")
            return {"added": 1, "modified": 0, "removed": 0}

    def test_sync_runs_the_import_after_the_bank_and_counts_a_missing_file(self):
        calls = []
        res = syncer.run(self.hub.hub, self.cfg.data_dir, self.Src(),
                         statements=lambda: (calls.append("statements"), statements.import_file(self.hub.hub, self.cfg.statements))[1])
        self.assertEqual(calls, ["statements"])
        self.assertEqual((res["state"], res["statements"]["file"]), ("done", "missing"))
        self.spool()
        self.hub.hub.execute("DELETE FROM settings WHERE key='sync.state'")
        res = syncer.run(self.hub.hub, self.cfg.data_dir, self.Src(fail=True),
                         statements=lambda: statements.import_file(self.hub.hub, self.cfg.statements))
        self.assertEqual((res["state"], res["statements"]["imported"]), ("failed", 4))

        def boom():
            raise ValueError("Brightwater Co-op 131.07")
        self.hub.hub.execute("DELETE FROM settings WHERE key='sync.state'")
        res = syncer.run(self.hub.hub, self.cfg.data_dir, self.Src(), statements=boom)
        self.assertEqual((res["state"], res["statements"]), ("done", {"file": "failed", "reason": "ValueError"}))
        assert_no_leak(self, json.dumps(res) + json.dumps(syncer.state(self.hub.hub)))

    def test_the_sync_command_imports_and_prints_counts_only(self):
        self.spool()
        self.hub.close()
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.cfg.bank_db), "MONEYHUB_STATEMENTS": str(self.cfg.statements),
               "MONEYHUB_BANK_SOURCE": "demo"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["sync"]), 0)
        res = json.loads(out.getvalue().split(" ", 1)[1])
        self.assertEqual(res["statements"]["imported"], 4)
        assert_no_leak(self, out.getvalue())
        self.hub = Hub(self.cfg)
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM bill_statements").fetchone()[0], 4)
        self.assertIn("statements=import_statements", (Path(cli.__file__)).read_text())


class Mapping(Base):
    def setUp(self):
        super().setUp()
        self.bright = self.bill(label="Brightwater Co-op", due_day=21, amount_cents=31700)
        self.lake = self.bill(label="Lakeside Gas", due_day=15, amount_cents=4000, paid_from="elsewhere")
        self.other = self.bill(label="Riverbend Rent", due_day=1, amount_cents=155000)

    def test_a_new_biller_asks_once_and_nothing_maps_itself(self):
        self.assertEqual(self.items(), {})
        self.imp()
        self.assertEqual(self.hub.hub.execute("SELECT count(*) FROM bills WHERE statement_key IS NOT NULL").fetchone()[0], 0)
        items = self.items()
        self.assertEqual(set(items), {f"statement:{k}" for k in (BRIGHT, LAKE, FIBER)})
        q = items[f"statement:{BRIGHT}"]
        self.assertEqual(q["question"], "Which bill is this? Brightwater Co-op?")
        self.assertEqual(q["options"][0], {"action": "map", "bill_id": self.bright["id"], "label": "Brightwater Co-op"})
        self.assertEqual(q["options"][-1], {"action": "not_tracked", "label": "Not a bill I track"})
        self.assertEqual(q["guess"]["bill_id"], self.bright["id"])
        self.assertIn({"action": "new", "label": "Add it as a new bill"}, q["more"])
        self.assertIn(self.other["id"], [o.get("bill_id") for o in q["more"]])
        self.assertEqual((q["impact_cents"], q["cents"]), (13107 * 12, 13107))
        portal = items[f"statement:{FIBER}"]
        self.assertEqual((portal["portal"], portal["impact_cents"]), (True, 0))
        self.assertEqual([o["action"] for o in portal["options"]], ["new", "not_tracked"])
        self.assertIsNone(portal["guess"])
        self.assertEqual({o["bill_id"] for o in portal["more"]}, {self.bright["id"], self.lake["id"], self.other["id"]})
        self.assertTrue(self.recon()["statements"]["ok"])

    def test_the_answer_sets_statement_key_and_can_be_undone(self):
        self.imp()
        key = f"statement:{BRIGHT}"
        st, res = self.fb(target="statement", id=BRIGHT, action="map", bill_id=self.bright["id"], check_key=key)
        self.assertEqual(st, 201, res)
        self.assertEqual(res["summary"], "Its statements now show on Brightwater Co-op")
        self.assertEqual(self.hub.hub.execute("SELECT statement_key FROM bills WHERE id=?", (self.bright["id"],)).fetchone()[0], BRIGHT)
        self.assertNotIn(key, self.items())
        b = self.bills()["Brightwater Co-op"]
        self.assertEqual(b["statement_line"], "From statement: $131.07 due Jun 21")
        self.assertTrue(self.recon()["statements"]["ok"])
        st, _ = self.hub.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})
        self.assertEqual(st, 200)
        self.assertIsNone(self.hub.hub.execute("SELECT statement_key FROM bills WHERE id=?", (self.bright["id"],)).fetchone()[0])
        self.assertIn(key, self.items())

    def test_not_a_bill_i_track_is_remembered(self):
        self.imp()
        key = f"statement:{FIBER}"
        st, res = self.fb(target="statement", id=FIBER, action="not_tracked", check_key=key)
        self.assertEqual(st, 201, res)
        self.assertNotIn(key, self.items())
        self.imp(SPOOL + [stmt(FIBER, "Fiberline", "2030-07-10")])
        self.assertNotIn(key, self.items())
        r = self.recon()["statements"]
        self.assertTrue(r["ok"])
        self.assertIn("1 not tracked", r["detail"])
        self.assertEqual(self.fb(target="statement", id=FIBER, action="not_tracked")[0], 409)
        self.hub.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})
        self.assertIn(key, self.items())

    def test_add_it_as_a_new_bill(self):
        self.imp(SPOOL + [stmt(MYSTERY, "Zephyr Phone", "2030-06-02", due="2030-06-25", amount=5500)])
        st, res = self.fb(target="statement", id=MYSTERY, action="new", check_key=f"statement:{MYSTERY}")
        self.assertEqual(st, 201, res)
        row = dict(self.hub.hub.execute("SELECT * FROM bills WHERE statement_key=?", (MYSTERY,)).fetchone())
        self.assertEqual((row["label"], row["source"], row["amount_cents"], row["due_day"]), ("Zephyr Phone", "statement", None, 25))
        self.assertEqual(self.bills()["Zephyr Phone"]["statement_line"], "From statement: $55.00 due Jun 25")
        self.assertIn(f"bill:{row['id']}", {i["key"] for i in self.hub.checks()["items"]})
        self.hub.handle("POST", f"/api/feedback/{res['id']}/undo", {}, {})
        self.assertIsNone(self.hub.hub.execute("SELECT 1 FROM bills WHERE label='Zephyr Phone'").fetchone())
        st, res = self.fb(target="statement", id=FIBER, action="new")
        self.assertEqual(st, 201, res)
        b = self.bills()["Fiberline"]
        self.assertEqual((b["matched"], b["statement_line"]), (True, "statement ready, open the biller app"))

    def test_one_bill_per_biller_and_bad_answers(self):
        self.imp()
        self.assertEqual(self.fb(target="statement", id=BRIGHT, action="map", bill_id=self.other["id"])[0], 201)
        self.assertEqual(self.fb(target="statement", id=BRIGHT, action="map", bill_id=self.bright["id"])[0], 201)
        keys = dict(self.hub.hub.execute("SELECT id, statement_key FROM bills").fetchall())
        self.assertEqual((keys[self.other["id"]], keys[self.bright["id"]]), (None, BRIGHT))
        self.assertTrue(self.recon()["statements"]["ok"])
        self.assertEqual(self.fb(target="statement", id="nobody-1", action="not_tracked")[0], 404)
        self.assertEqual(self.fb(target="statement", id=LAKE, action="map", bill_id=999)[0], 404)
        self.assertEqual(self.fb(target="statement", id=LAKE, action="map")[0], 400)
        self.assertEqual(self.fb(target="statement", id=LAKE, action="not_tracked", bill_id=self.lake["id"])[0], 400)
        self.assertEqual(self.fb(target="bill", id=str(self.lake["id"]), action="card", bill_id=self.lake["id"])[0], 400)
        self.hub.patch_bill(self.other["id"], {"active": False})
        self.assertEqual(self.fb(target="statement", id=LAKE, action="map", bill_id=self.other["id"])[0], 404)
        self.hub.patch_bill(self.bright["id"], {"active": False})
        self.assertIn(f"statement:{BRIGHT}", self.items())
        self.assertTrue(self.recon()["statements"]["ok"])


class Bills(Base):
    def setUp(self):
        super().setUp()
        self.bright = self.bill(label="Brightwater Co-op", due_day=21, amount_cents=31700)
        self.lake = self.bill(label="Lakeside Gas", due_day=15, amount_cents=4000, paid_from="elsewhere")

    def map(self, key: str, bid: int) -> None:
        st, res = self.fb(target="statement", id=key, action="map", bill_id=bid)
        self.assertEqual(st, 201, res)

    def test_prior_paid_marks_the_previous_period_paid(self):
        self.imp()
        self.map(LAKE, self.lake["id"])
        st = self.bills()["Lakeside Gas"]["statement"]
        self.assertEqual((st["amount_cents"], st["due_date"], st["paid_cents"]), (4480, "2030-07-15", None))
        self.assertEqual((st["prior"]["due_date"], st["prior"]["amount_cents"], st["prior"]["paid_cents"]), ("2030-06-15", 4012, 4012))
        self.assertIsNone(statements.amount_for(self.bills()["Lakeside Gas"], date(2030, 6, 15)))
        self.assertEqual(statements.amount_for(self.bills()["Lakeside Gas"], date(2030, 7, 15)), 4480)
        self.imp([SPOOL[1]])
        self.hub.hub.execute("DELETE FROM bill_statements WHERE due_date='2030-07-15'")
        self.hub._bump()
        st = self.bills()["Lakeside Gas"]["statement"]
        self.assertEqual((st["due_date"], st["paid_cents"], st["prior"]), ("2030-06-15", None, None))

    def test_a_zero_prior_paid_does_not_mark_the_previous_period_paid(self):
        self.imp([SPOOL[1], {**SPOOL[2], "prior_paid_cents": 0}])
        self.map(LAKE, self.lake["id"])
        st = self.bills()["Lakeside Gas"]["statement"]
        self.assertEqual((st["prior"]["due_date"], st["prior"]["paid_cents"]), ("2030-06-15", None))
        self.assertEqual(statements.amount_for(self.bills()["Lakeside Gas"], date(2030, 6, 15)), 4012)
        rows = [{"id": 1, "biller_key": LAKE, "statement_date": "2030-05-20", "due_date": "2030-06-15", "period_end": None,
                 "amount_cents": 4012, "prior_paid_cents": None},
                {"id": 2, "biller_key": LAKE, "statement_date": "2030-06-18", "due_date": "2030-07-15", "period_end": None,
                 "amount_cents": 4480, "prior_paid_cents": 0}]
        self.assertEqual([p["paid_cents"] for p in statements.periods(rows)[LAKE]], [None, None])
        rows[1]["prior_paid_cents"] = 1
        self.assertEqual([p["paid_cents"] for p in statements.periods(rows)[LAKE]], [1, None])

    def test_a_credit_statement_says_nothing_due_and_leaves_the_push(self):
        home0, safe0 = self.hub.home(), self.hub.data()["safe"]
        self.assertEqual([x["merchant"] for x in home0["tomorrow"]["bills"]], ["Brightwater Co-op"])
        r = self.imp([stmt(BRIGHT, "Brightwater Co-op", "2030-06-01", due="2030-06-21", amount=-500)])
        self.assertEqual((r["imported"], r["malformed"]), (1, 0))
        self.map(BRIGHT, self.bright["id"])
        b = self.bills()["Brightwater Co-op"]
        self.assertEqual((b["statement_line"], b["statement"]["amount_cents"]), ("From statement: credit, nothing due", -500))
        self.assertIsNone(statements.amount_for(b, AS_OF.replace(day=21)))
        self.assertTrue(statements.credit_for(b, AS_OF.replace(day=21)))
        home = self.hub.home()
        self.assertEqual(home["tomorrow"]["bills"], [])
        self.assertIsNone(home["tomorrow"]["cash_after_cents"])
        self.assertIsNone(notify.compose_bill(home))
        self.assertEqual(self.hub.data()["safe"], safe0)
        self.bill(label="Quillfeather Kiln", due_day=21, amount_cents=2500)
        home1 = self.hub.home()["tomorrow"]
        self.assertEqual([(x["merchant"], x["amount_cents"]) for x in home1["bills"]], [("Quillfeather Kiln", 2500)])
        safe1 = self.hub.data()["safe"]
        self.assertEqual(home1["cash_after_cents"], engine.cash_after(safe1, "2030-06-21"))
        self.assertNotIn("Brightwater", notify.compose_bill(self.hub.home())["body"])

    def test_an_undated_credit_leaves_the_push_for_the_period_it_covers(self):
        quill = self.bill(label="Quillfeather Kiln", due_day=21, amount_cents=31700)
        self.bill(label="Orrery Linkup", due_day=21, amount_cents=7000)
        cash0, safe0 = self.hub.home()["tomorrow"]["cash_after_cents"], self.hub.data()["safe"]
        self.assertIn("Quillfeather Kiln", [x["merchant"] for x in self.hub.home()["tomorrow"]["bills"]])
        self.imp([stmt(BRIGHT, "Quillfeather Kiln", "2030-06-01", amount=-500)])
        self.map(BRIGHT, quill["id"])
        b = self.bills()["Quillfeather Kiln"]
        self.assertEqual((b["statement_line"], b["statement"]["due_date"]), ("From statement: credit, nothing due", None))
        self.assertTrue(statements.credit_for(b, date(2030, 6, 21)))
        self.assertFalse(statements.credit_for(b, date(2030, 7, 21)))
        home = self.hub.home()
        self.assertEqual([(x["merchant"], x["amount_cents"]) for x in home["tomorrow"]["bills"]],
                         [("Brightwater Co-op", 31700), ("Orrery Linkup", 7000)])
        self.assertEqual(home["tomorrow"]["cash_after_cents"], cash0)
        ev = notify.compose_bill(home)
        self.assertNotIn("Quillfeather", ev["body"])
        self.assertEqual(ev["figures"]["amounts"], [31700, 7000])
        self.assertEqual(self.hub.data()["safe"], safe0)
        self.hub.hub.execute("DELETE FROM bill_statements"); self.hub._bump()
        self.imp([stmt(BRIGHT, "Quillfeather Kiln", "2030-06-01", amount=-500, period="2030-05-28")])
        self.assertNotIn("Quillfeather Kiln", [x["merchant"] for x in self.hub.home()["tomorrow"]["bills"]])
        self.hub.hub.execute("DELETE FROM bill_statements"); self.hub._bump()
        self.imp([stmt(BRIGHT, "Quillfeather Kiln", "2030-06-01", amount=-500, period="2030-04-30")])
        self.assertEqual([(x["merchant"], x["amount_cents"], x["estimate"]) for x in self.hub.home()["tomorrow"]["bills"]
                          if x["merchant"] == "Quillfeather Kiln"], [("Quillfeather Kiln", 31700, True)])
        self.hub.hub.execute("DELETE FROM bill_statements"); self.hub._bump()
        self.imp([stmt(BRIGHT, "Quillfeather Kiln", "2030-06-01", amount=900)])
        self.assertEqual([(x["merchant"], x["amount_cents"], x["estimate"]) for x in self.hub.home()["tomorrow"]["bills"]
                          if x["merchant"] == "Quillfeather Kiln"], [("Quillfeather Kiln", 31700, True)])

    def test_a_resent_statement_is_one_period(self):
        again = {**stmt(LAKE, "Lakeside Gas", "2030-05-21", due="2030-06-15", amount=4012), "ref_hash": "f" * 32}
        self.imp(SPOOL + [again])
        self.map(LAKE, self.lake["id"])
        st = self.bills()["Lakeside Gas"]["statement"]
        self.assertEqual((st["count"], st["prior"]["paid_cents"]), (2, 4012))

    def test_portal_only_says_open_the_biller_app(self):
        self.imp()
        self.map(FIBER, self.bright["id"])
        b = self.bills()["Brightwater Co-op"]
        self.assertEqual((b["statement"]["portal"], b["statement_line"]), (True, "statement ready, open the biller app"))
        self.assertIsNone(statements.amount_for(b, date(2030, 6, 21)))
        tm = self.hub.home()["tomorrow"]
        self.assertEqual([(x["merchant"], x["amount_cents"], x["statement"]) for x in tm["bills"]], [("Brightwater Co-op", 31700, False)])

    def test_paid_elsewhere_carries_real_figures_and_stays_out_of_safe_to_spend(self):
        safe0 = self.hub.data()["safe"]
        self.imp()
        self.map(LAKE, self.lake["id"])
        d = self.hub.data()
        b = {x["label"]: x for x in d["bills"]["bills"]}["Lakeside Gas"]
        self.assertEqual(b["statement_line"], "From statement: $44.80 due Jul 15")
        self.assertEqual(b["paid_from"], "elsewhere")
        self.assertEqual(d["safe"]["safe_cents"], safe0["safe_cents"])
        self.assertNotIn("Lakeside Gas", [x["merchant"] for x in d["safe"]["bills"]])
        tm = engine.bills_on(date(2030, 7, 15), AS_OF, d["recurring"], d["bills"]["bills"], d["safe"])
        self.assertNotIn("Lakeside Gas", [x["merchant"] for x in tm["bills"]])
        st, rec = self.hub.handle("GET", "/api/recurring", {}, None)
        self.assertEqual({x["label"]: x for x in rec["bills"]}["Lakeside Gas"]["statement"]["amount_cents"], 4480)

    def test_the_bill_tomorrow_push_uses_the_statement_amount(self):
        home0 = self.hub.home()
        ev0 = notify.compose_bill(home0)
        self.assertEqual(home0["tomorrow"]["bills"][0]["amount_cents"], 31700)
        self.assertIn("estimate, from your list", ev0["body"])
        self.imp()
        self.map(BRIGHT, self.bright["id"])
        home = self.hub.home()
        tm = home["tomorrow"]
        item = next(x for x in tm["bills"] if x["merchant"] == "Brightwater Co-op")
        self.assertEqual((item["amount_cents"], item["statement"], item["estimate"], item["variable"]), (13107, True, False, False))
        self.assertEqual(tm["cash_after_cents"], home0["tomorrow"]["cash_after_cents"] - (13107 - 31700))
        ev = notify.compose_bill(home)
        self.assertEqual(ev["figures"]["amounts"], [13107])
        self.assertIn("from the statement", ev["body"])
        self.assertNotIn("estimate", ev["body"])
        for v in (BRIGHT, SPOOL[0]["ref_hash"]):
            self.assertNotIn(v, json.dumps(ev))
        self.assertNotIn("131", ev["body_private"])

    def test_queued_push_events_carry_no_statement_identifiers(self):
        from tests.test_push import at
        self.imp()
        self.map(BRIGHT, self.bright["id"])
        self.hub.hub.execute("INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, created_at) VALUES(?,?,?,?,?)",
                             ("https://fcm.googleapis.com/fcm/send/x", "p", "a", "v", hubdb.now()))
        res = notify.run(self.hub, now=at(AS_OF, 19), key=None, phase="queue")
        self.assertGreaterEqual(res["queued"], 1)
        ev = hubdb.rows(self.hub.hub, "SELECT * FROM push_events WHERE kind='bill'")
        self.assertEqual(len(ev), 1)
        self.assertIn("from the statement", ev[0]["body"])
        dump = json.dumps(hubdb.rows(self.hub.hub, "SELECT * FROM push_events")) + json.dumps(res)
        for v in (BRIGHT, LAKE, FIBER, SPOOL[0]["ref_hash"], "Lakeside", "Fiberline"):
            self.assertNotIn(v, dump)

    def test_bills_on_unit_series_and_list(self):
        listed = [{"id": 1, "label": "Fiberline", "matched": True, "series_key": "fiberline|out", "active": 1,
                   "statement": {"amount_cents": 7450, "due_date": "2030-07-07", "paid_cents": None, "prior": None}},
                  {"id": 2, "label": "Brightwater Co-op", "matched": False, "active": 1, "due_day": 7, "amount_cents": None,
                   "statement": {"amount_cents": 12000, "due_date": "2030-07-07", "paid_cents": None, "prior": None}}]
        rec = [{"active": True, "kind": "bill", "status": None, "next_expected": "2030-07-07", "merchant": "Fiberline", "merchant_key": "fiberline",
                "series_key": "fiberline|out", "typical_cents": 6999, "variable": True, "occurrences": 6}]
        safe = {"available_cents": 100000, "bills": [{"series_key": "fiberline|out", "date": "2030-07-07", "amount_cents": 6999, "bill_cents": 6999}]}
        out = engine.bills_on(date(2030, 7, 7), date(2030, 7, 6), rec, listed, safe)
        self.assertEqual([(x["merchant"], x["amount_cents"], x["statement"], x["variable"]) for x in out["bills"]],
                         [("Fiberline", 7450, True, False), ("Brightwater Co-op", 12000, True, False)])
        self.assertEqual(out["cash_after_cents"], 100000 - 7450 - 12000)
        self.assertEqual(out["total_cents"], 7450 + 12000)
        listed[0]["statement"]["due_date"] = "2030-07-20"
        listed[1]["statement"]["amount_cents"] = None
        out = engine.bills_on(date(2030, 7, 7), date(2030, 7, 6), rec, listed, safe)
        self.assertEqual([(x["merchant"], x["amount_cents"], x["statement"]) for x in out["bills"]], [("Fiberline", 6999, False)])
        self.assertEqual(out["cash_after_cents"], 100000 - 6999)
        listed[0]["statement"].update(amount_cents=-500, due_date="2030-07-07")
        listed[1]["statement"]["amount_cents"] = -1200
        listed[1]["amount_cents"] = 31700
        out = engine.bills_on(date(2030, 7, 7), date(2030, 7, 6), rec, listed, safe)
        self.assertEqual((out["bills"], out["total_cents"], out["cash_after_cents"]), ([], 0, None))
        listed[1]["statement"]["amount_cents"] = 12000
        out = engine.bills_on(date(2030, 7, 7), date(2030, 7, 6), rec, listed, safe)
        self.assertEqual([x["merchant"] for x in out["bills"]], ["Brightwater Co-op"])
        self.assertEqual(out["cash_after_cents"], 100000 - 6999 - 12000)


class Reconcile(Base):
    BASE8 = ["partition", "pending", "balances", "signs", "safe", "taxonomy", "archived", "splits"]

    def test_the_eight_stay_green_and_the_new_check_runs(self):
        for step in ("empty", "imported", "answered"):
            if step == "imported":
                self.imp()
            if step == "answered":
                b = self.bill(label="Brightwater Co-op", due_day=21, amount_cents=31700)
                self.fb(target="statement", id=BRIGHT, action="map", bill_id=b["id"])
                self.fb(target="statement", id=LAKE, action="not_tracked")
            checks = self.hub.data()["reconcile"]["checks"]
            ids = [c["id"] for c in checks]
            self.assertEqual(ids[:8], self.BASE8)
            self.assertEqual([c["ok"] for c in checks[:8]], [True] * 8, step)
            self.assertEqual(ids[-8:], ["statements", "folder_categories", "folder_totals", "folder_category_match", "folder_once",
                                        "rules", "planner", "projection"])
            self.assertTrue(all(c["ok"] for c in checks), (step, [c["id"] for c in checks if not c["ok"]]))
        detail = self.recon()["statements"]["detail"]
        self.assertEqual(detail, "3 billers with statements: 1 on a bill, 1 asking under Check these, 1 not tracked; "
                                 "0 with no home, 0 on two bills, 0 asked again after an answer")
        assert_no_leak(self, json.dumps(self.hub.reconcile()))

    def test_the_invariant_alone(self):
        ok = {"billers": {"a", "b", "c"}, "bill_keys": ["a"], "not_tracked": {"b"}, "open": ["c"]}
        self.assertTrue(engine.statement_check(ok)["ok"])
        for bad, why in (({**ok, "open": []}, "1 with no home"), ({**ok, "bill_keys": ["a", "a"]}, "1 on two bills"),
                         ({**ok, "open": ["c", "b"]}, "1 asked again after an answer")):
            r = engine.statement_check(bad)
            self.assertFalse(r["ok"])
            self.assertIn(why, r["detail"])

    def test_a_question_the_app_drops_turns_only_this_check_red(self):
        self.imp()
        orig = statements.open_items

        def drops_portal(rows, bills, nt):
            return [i for i in orig(rows, bills, nt) if not i["portal"]]
        with mock.patch("moneyhub_oss.statements.open_items", drops_portal):
            self.hub._bump()
            failed = [c["id"] for c in self.hub.data()["reconcile"]["checks"] if not c["ok"]]
        self.assertEqual(failed, ["statements"])

    def test_the_cli_reconcile_lists_it(self):
        self.imp()
        out = io.StringIO()
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.cfg.bank_db), }
        self.hub.close()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["reconcile"]), 0)
        self.hub = Hub(self.cfg)
        self.assertIn("PASS Every statement has a home: 3 billers with statements", out.getvalue())
        assert_no_leak(self, out.getvalue())


if __name__ == "__main__":
    unittest.main()
