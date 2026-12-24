"""What is left after the program is stopped in the middle of a save, and what a deleted thing leaves behind."""
import contextlib
import io
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from moneyhub_oss import cli, fixture, migrations
from moneyhub_oss.api import ApiError, Hub
from moneyhub_oss.config import Config
from moneyhub_oss.server import App
from moneyhub_oss.source import connect_ro, mend
from moneyhub_oss.sources import setup, store


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.bank = self.dir / "bank.sqlite"
        self.cfg = Config(data_dir=self.dir / "hub", bank_db=self.bank)
        self.cfg.data_dir.mkdir(mode=0o700)

    def cut_off(self):
        """The bank file as a kill in the middle of the next write leaves it: half written, with its journal."""
        live = self.dir / "live.sqlite"
        if not live.exists():
            shutil.copy(self.bank, live)
        rw = sqlite3.connect(live, isolation_level=None)
        rw.execute("PRAGMA cache_size=2")
        rw.execute("BEGIN IMMEDIATE")
        rw.execute("UPDATE transactions SET amount_cents=1, name='half written, longer than the name it had before'")
        self.bank.unlink()
        for end in ("", "-journal"):
            shutil.copy(f"{live}{end}", f"{self.bank}{end}")
        rw.execute("ROLLBACK")
        rw.close()
        with contextlib.closing(sqlite3.connect(f"file:{self.bank}?mode=ro", uri=True)) as ro, \
                self.assertRaises(sqlite3.OperationalError):
            ro.execute("SELECT 1 FROM items")


class CutOffBankWrite(Base):
    def setUp(self):
        super().setUp()
        fixture.build(self.bank)
        with contextlib.closing(sqlite3.connect(self.bank)) as db, db:
            store.ensure_schema(db)
            db.execute("INSERT INTO source_settings VALUES('simplefin','simplefin','x','2030-01-01')")
        with contextlib.closing(connect_ro(self.bank)) as ro:
            self.saved = [tuple(r) for r in ro.execute("SELECT transaction_id, amount_cents, name FROM transactions ORDER BY 1")]

    def rows(self, conn):
        return [tuple(r) for r in conn.execute("SELECT transaction_id, amount_cents, name FROM transactions ORDER BY 1")]

    def test_the_app_undoes_it_at_start_and_while_open(self):
        self.cut_off()
        hub = Hub(self.cfg)
        self.addCleanup(hub.close)
        self.assertEqual(self.rows(hub.money.conn), self.saved)
        self.cut_off()
        hub.data()
        self.assertEqual(self.rows(hub.money.conn), self.saved)

    def test_the_saved_bank_source_is_still_known(self):
        self.cut_off()
        self.assertEqual(setup.stored_kinds(self.bank), ["simplefin"])

    def test_a_sync_that_cannot_read_the_bank_says_so(self):
        self.bank.write_bytes(b"this is no database, " * 100)
        with self.assertRaisesRegex(RuntimeError, "can't be read"), contextlib.redirect_stdout(io.StringIO()):
            cli._sync_run(self.cfg)

    def test_a_running_import_is_not_touched_or_waited_for(self):
        with contextlib.closing(sqlite3.connect(self.bank, isolation_level=None)) as rw:
            for how in ("IMMEDIATE", "EXCLUSIVE"):
                rw.execute(f"BEGIN {how}")
                rw.execute("UPDATE items SET last_error_code=?", (how,))
                start = time.monotonic()
                mend(self.bank)
                self.assertLess(time.monotonic() - start, 1)
                rw.execute("COMMIT")
                self.assertEqual(rw.execute("SELECT DISTINCT last_error_code FROM items").fetchall(), [(how,)])

    @unittest.skipIf(os.geteuid() == 0, "root can write anywhere")
    def test_a_read_only_folder_stays_as_it_is(self):
        self.cut_off()
        before = self.bank.read_bytes()
        os.chmod(self.bank, 0o400)
        os.chmod(self.dir, 0o500)
        self.addCleanup(os.chmod, self.dir, 0o700)
        with contextlib.redirect_stderr(io.StringIO()), contextlib.closing(connect_ro(self.bank)) as ro, \
                self.assertRaises(sqlite3.OperationalError):
            ro.execute("SELECT 1 FROM items")
        self.assertEqual(self.bank.read_bytes(), before)

    def test_a_missing_file_is_still_an_empty_bank(self):
        self.bank.unlink()
        Path(f"{self.bank}-journal").write_bytes(b"left over")
        with contextlib.closing(connect_ro(self.bank)) as ro:
            self.assertEqual(ro.execute("SELECT count(*) FROM transactions").fetchone()[0], 0)
        self.assertFalse(self.bank.exists())


DAY, LATER = "2025-01-01T00:00:00+00:00", "2025-03-01T00:00:00+00:00"


def old_store(conn):
    """What 0.1.1 left: bill 2 has a deleted bill's id and its leftovers, bills 3 and 8 are gone, bill 1 and 2 have their own."""
    for bid, at in ((1, DAY), (2, LATER)):
        conn.execute("INSERT INTO bills(id, label, due_day, amount_cents, created_at, updated_at) VALUES(?,?,5,1000,?,?)", (bid, f"Bill {bid}", at, at))
    for table, cols in (("series_rules", "field, scope, from_date, series_key, created_at"), ("check_marks", "action, key, updated_at")):
        for bid, at in ((1, LATER), (2, DAY), (8, DAY)):
            fixed = ("skip", "one", "2025-05-05") if table == "series_rules" else ("later",)
            conn.execute(f"INSERT INTO {table}({cols}) VALUES({','.join('?' * (len(fixed) + 2))})", (*fixed, f"bill:{bid}", at))
    conn.execute("INSERT INTO series_rules(field, scope, from_date, series_key, created_at) VALUES('amount','forward','2025-05-05','bill:2','2025-04-01T00:00:00+00:00')")
    conn.execute("INSERT INTO series_rules(field, scope, from_date, series_key, created_at) VALUES('skip','one','2025-05-05','gym|out',?)", (DAY,))
    conn.execute("INSERT INTO rules(id, pattern, created_at) VALUES(1, 'x', ?)", (LATER,))
    conn.execute("INSERT INTO goals(id, name, target_cents, created_at) VALUES(4, 'Trip', 100, ?)", (DAY,))
    for kind, ref, at in (("bill", "1", LATER), ("bill", "2", DAY), ("rule", "1", DAY), ("rule", "6", DAY), ("merchant", "gym", DAY)):
        conn.execute("INSERT INTO folder_members(folder_id, kind, ref, created_at) VALUES(1,?,?,?)", (kind, ref, at))


class AnIdIsUsedOnce(Base):
    def setUp(self):
        super().setUp()
        fixture.build(self.bank)

    def hub(self):
        hub = Hub(self.cfg)
        self.addCleanup(hub.close)
        return hub

    def left(self, hub, bid):
        rules = hub.hub.execute("SELECT count(*) FROM series_rules WHERE undone_at IS NULL AND series_key=?", (f"bill:{bid}",)).fetchone()[0]
        marks = hub.hub.execute("SELECT count(*) FROM check_marks WHERE key=?", (f"bill:{bid}",)).fetchone()[0]
        links = hub.hub.execute("SELECT count(*) FROM folder_members WHERE kind='bill' AND ref=?", (str(bid),)).fetchone()[0]
        return rules, marks, links

    def test_a_new_bill_gets_nothing_from_a_deleted_one(self):
        hub = self.hub()
        old = hub.add_bill({"label": "Old gym", "due_day": 5, "amount_cents": 4000})["id"]
        due = next(o["orig_date"] for o in hub.data()["projection"]["occurrences"] if o["key"] == f"bill:{old}")
        hub.add_series_rule({"series_key": f"bill:{old}", "field": "skip", "scope": "one", "from_date": due})
        hub.delete_bill(old)
        self.assertEqual(self.left(hub, old), (0, 0, 0))
        new = hub.add_bill({"label": "Daycare", "due_day": 5, "amount_cents": 40000})["id"]
        self.assertNotEqual(new, old)
        self.assertEqual(self.left(hub, new), (0, 0, 0))
        self.assertIn(due, [o["orig_date"] for o in hub.data()["projection"]["occurrences"] if o["key"] == f"bill:{new}"])
        self.assertEqual(hub.data()["planner"]["unresolved_rules"], 0)

    def test_goals_and_rules_do_not_use_an_id_again(self):
        hub = self.hub()
        for add, drop, body in ((hub.add_goal, hub.delete_goal, {"name": "Trip", "target_cents": 5000}),
                                (hub.add_rule, hub.delete_rule, {"pattern": "gym", "category": "dining"})):
            first = add(dict(body))["id"]
            drop(first)
            self.assertGreater(add(dict(body))["id"], first)

    def test_a_deleted_bill_does_not_block_the_undo_of_a_folder(self):
        hub = self.hub()
        slug = hub.feedback_folder({"action": "create", "name": "Nest"})["folder"]["slug"]
        bill, other = (hub.add_bill({"label": label, "due_day": 5, "amount_cents": 4000})["id"] for label in ("Rent", "Power"))
        add = lambda kind, ref: hub.feedback_folder({"action": "add", "slug": slug, "kind": kind, "ref": str(ref)})["id"]
        shown = lambda: [(m["kind"], m["label"], m["detail"]) for m in hub.folder_page(slug, {})["members"]]
        add("bill", bill)
        groceries = add("category", "groceries")
        hub.delete_bill(bill)
        hub.undo_feedback(groceries)
        self.assertEqual(shown(), [("bill", f"Bill {bill}", "no longer on your list: brings nothing")])
        hub.feedback_folder({"action": "remove", "slug": slug, "kind": "bill", "ref": str(bill)})
        self.assertEqual((shown(), hub.add_bill({"label": "Gym", "due_day": 5, "amount_cents": 1})["id"]), ([], other + 1))

    def test_an_upgrade_leaves_the_undo_of_a_folder_as_it_was(self):
        """0.1.1 used ids again. Bill 2 went from the folder, bill 1 did not, and then both were deleted."""
        hub = self.hub()
        slug = hub.feedback_folder({"action": "create", "name": "Nest"})["folder"]["slug"]
        first, last = (hub.add_bill({"label": label, "due_day": 5, "amount_cents": 4000})["id"] for label in ("Rent", "Power"))
        change = lambda action, kind, ref: hub.feedback_folder({"action": action, "slug": slug, "kind": kind, "ref": str(ref)})["id"]
        for bid in (first, last):
            change("add", "bill", bid)
        gone = change("remove", "bill", last)
        groceries = change("add", "category", "groceries")
        hub.hub.executescript(f"DELETE FROM bills; DELETE FROM sqlite_sequence; {migrations.IDS_LEFT}")
        new = hub.add_bill({"label": "Daycare", "due_day": 5, "amount_cents": 40000})["id"]
        hub.undo_feedback(groceries)
        hub.undo_feedback(gone)
        self.assertEqual([(m["ref"], m["label"]) for m in hub.folder_page(slug, {})["members"]], [("1", "Bill 1"), ("2", "Bill 2")])
        self.assertEqual((first, last, new), (1, 2, 3))

    def test_an_upgrade_keeps_what_is_each_bills_own(self):
        conn = migrations.open_store(self.cfg.hub_db)
        migrations.apply(conn, target=15)
        old_store(conn)
        before = [tuple(r) for r in conn.execute("SELECT * FROM bills ORDER BY id")]
        conn.close()
        hub = self.hub()
        self.assertEqual([tuple(r) for r in hub.hub.execute("SELECT * FROM bills ORDER BY id")], before)
        self.assertEqual([self.left(hub, bid) for bid in (1, 2, 8)], [(1, 1, 1), (1, 0, 0), (0, 0, 0)])
        self.assertEqual([r[0] for r in hub.hub.execute("SELECT field FROM series_rules WHERE undone_at IS NULL ORDER BY id")], ["skip", "amount", "skip"])
        self.assertEqual([tuple(r) for r in hub.hub.execute("SELECT kind, ref FROM folder_members WHERE folder_id=1 AND created_by='user' ORDER BY 1")],
                         [("bill", "1"), ("merchant", "gym"), ("rule", "6")])
        self.assertEqual(hub.add_bill({"label": "New", "due_day": 1, "amount_cents": 1})["id"], 9)
        self.assertEqual(hub.add_rule({"pattern": "gym", "category": "dining"})["id"], 7)
        self.assertEqual(hub.add_goal({"name": "Car", "target_cents": 100})["id"], 5)


class OpenHub(Base):
    def setUp(self):
        super().setUp()
        fixture.build(self.bank)
        self.hub = Hub(self.cfg)
        self.addCleanup(self.hub.close)


class AllOrNothing(OpenHub):
    """A stop half way through, here a refused third row, must leave everything as it was."""

    def stop_at(self, event, table, count):
        self.hub.hub.executescript(f"CREATE TABLE seen(x); CREATE TRIGGER stop BEFORE {event} ON {table} WHEN (SELECT count(*) FROM seen)>={count} "
                                   f"BEGIN SELECT RAISE(ABORT, 'stopped'); END; CREATE TRIGGER count AFTER {event} ON {table} BEGIN INSERT INTO seen VALUES(1); END")

    def all(self):
        return {t: [tuple(r) for r in self.hub.hub.execute(f"SELECT * FROM {t} ORDER BY rowid")]
                for t in ("bills", "budgets", "taxonomy", "rules", "merchants", "txn_overrides")}

    def test_use_this_plan(self):
        self.stop_at("INSERT", "budgets", 2)
        with self.assertRaises(sqlite3.Error):
            self.hub.adopt_suggestions()
        self.assertEqual(self.all()["budgets"], [])
        self.hub.hub.execute("DROP TRIGGER stop")
        self.assertGreater(self.hub.adopt_suggestions()["created"], 2)

    def test_merging_categories(self):
        self.hub.add_rule({"pattern": "cafe", "category": "dining.coffee"})
        self.hub.set_budget({"category": "dining", "amount_cents": 100})
        before = self.all()
        self.stop_at("UPDATE", "taxonomy", 1)
        with self.assertRaises(sqlite3.Error):
            self.hub.patch_node("dining", {"merge_into": "groceries"})
        self.assertEqual(self.all(), before)

    def test_confirming_subscriptions(self):
        ids = [self.hub.add_bill({"label": f"Sub {n}", "kind": "subscription", "cadence": "monthly", "next_date": "2030-01-05", "amount_cents": 100})["id"]
               for n in range(3)]
        self.hub.hub.execute("UPDATE bills SET state='suggested'")
        before = self.all()
        self.stop_at("UPDATE", "bills", 2)
        with self.assertRaises(sqlite3.Error):
            self.hub.confirm_subs({"items": [{"id": i, "ok": True} for i in ids]})
        self.assertEqual(self.all(), before)


class UndoKeepsLaterChanges(OpenHub):
    def sub(self, **kw):
        bid = self.hub.add_bill({"label": "Gym", "kind": "subscription", "cadence": "monthly", "next_date": "2030-01-05", "amount_cents": 1000, **kw})["id"]
        return bid, lambda: dict(self.hub.hub.execute("SELECT * FROM bills WHERE id=?", (bid,)).fetchone())

    def test_confirmed_subscriptions(self):
        bid, row = self.sub()
        self.hub.hub.execute("UPDATE bills SET state='suggested'")
        undo = self.hub.confirm_subs({"items": [{"id": bid, "ok": True}]})["before"]
        self.hub.patch_bill(bid, {"note": "a note is not undone"})
        self.hub.confirm_subs({"items": undo})
        self.assertEqual((row()["state"], row()["note"]), ("suggested", "a note is not undone"))
        undo = self.hub.confirm_subs({"items": [{"id": bid, "ok": True}]})["before"]
        self.hub.patch_bill(bid, {"amount_cents": 1700})
        with self.assertRaises(ApiError) as refused:
            self.hub.confirm_subs({"items": undo})
        self.assertEqual((refused.exception.status, row()["amount_cents"], row()["state"]), (409, 1700, "confirmed"))

    def test_a_cancelled_trial(self):
        bid, row = self.sub(trial=True, trial_ends_on="2030-01-05")
        first = row()["ends_on"]
        self.hub.trial_action(bid, {"action": "cancelled"})
        self.hub.trial_undo(bid)
        self.assertEqual((row()["ends_on"], row()["trial_state"]), (first, "confirmed"))
        self.hub.trial_action(bid, {"action": "cancelled"})
        self.hub.patch_bill(bid, {"ends_on": "2031-02-03"})
        with self.assertRaises(ApiError) as refused:
            self.hub.trial_undo(bid)
        self.assertEqual((refused.exception.status, row()["ends_on"], row()["trial_state"]), (409, "2031-02-03", "cancelled"))


class TheSessionKey(Base):
    def test_an_empty_one_heals_and_one_with_content_stays(self):
        path = self.cfg.session_key
        path.write_bytes(b"")
        app = SimpleNamespace(cfg=self.cfg)
        key = App._load_key(app)
        self.assertEqual((len(key), path.read_bytes(), App._load_key(app)), (32, key, key))
        path.write_bytes(b"short")
        self.assertEqual((App._load_key(app), path.read_bytes()), (b"short", b"short"))

    def test_a_file_left_by_a_stopped_start_does_not_open_it_to_others(self):
        left = self.cfg.data_dir / "session.key.new"
        left.write_bytes(b"")
        left.chmod(0o644)
        App._load_key(SimpleNamespace(cfg=self.cfg))
        self.assertEqual((self.cfg.session_key.stat().st_mode & 0o777, left.exists()), (0o600, False))


class AFullDisk(OpenHub):
    def test_a_save_in_several_steps_keeps_the_reason(self):
        pages = self.hub.hub.execute("PRAGMA page_count").fetchone()[0]
        self.hub.hub.execute(f"PRAGMA max_page_count={pages}")
        with self.assertRaisesRegex(sqlite3.OperationalError, "disk is full"), self.hub._tx():
            self.hub.hub.execute("INSERT INTO settings VALUES('x', ?)", ("x" * 200000,))


if __name__ == "__main__":
    unittest.main()
