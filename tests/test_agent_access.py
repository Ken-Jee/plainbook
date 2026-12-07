from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from moneyhub_oss import hubdb
from moneyhub_oss.agents import audit, scopes, tokens
from tests.agent_state import seed_owner_state


class ScopeChecks(unittest.TestCase):
    def test_denied_by_default_and_by_unknown_names(self):
        for data_type in scopes.DATA_TYPES:
            for mode in scopes.MODES:
                with self.subTest(data_type=data_type, mode=mode):
                    self.assertFalse(scopes.allows(None, data_type, mode))
                    self.assertFalse(scopes.allows(scopes.Grant(), data_type, mode))
        self.assertFalse(scopes.allows(scopes.Grant.of(("transactions", "read")), "transactions", "delete"))
        self.assertFalse(scopes.allows(scopes.Grant.of(("transactions", "read")), "secrets", "read"))

    def test_a_scope_list_allows_only_what_it_names(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read"), scopes.Scope("bills", "write"))
        self.assertTrue(scopes.allows(grant, "transactions", "read"))
        self.assertFalse(scopes.allows(grant, "transactions", "write"))
        self.assertTrue(scopes.allows(grant, "bills", "write"))
        self.assertFalse(scopes.allows(grant, "bills", "read"))
        self.assertFalse(scopes.allows(grant, "accounts", "read"))

    def test_a_write_scope_does_not_imply_read(self):
        grant = scopes.Grant.of(("budgets", "write"))
        self.assertTrue(scopes.allows(grant, "budgets", "write"))
        self.assertFalse(scopes.allows(grant, "budgets", "read"))

    def test_the_account_filter(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", accounts=("acc_chk", "acc_sav")))
        self.assertTrue(scopes.allows(grant, "transactions", "read", account="acc_chk"))
        self.assertTrue(scopes.allows(grant, "transactions", "read", account="acc_sav"))
        self.assertFalse(scopes.allows(grant, "transactions", "read", account="acc_card"))
        self.assertFalse(scopes.allows(grant, "transactions", "read"))
        wide = scopes.Grant.of(scopes.Scope("transactions", "read"))
        self.assertTrue(scopes.allows(wide, "transactions", "read", account="acc_card"))
        self.assertTrue(scopes.allows(wide, "transactions", "read"))

    def test_the_date_window(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", date_from="2030-01-01", date_to="2030-06-30"))
        self.assertTrue(scopes.allows(grant, "transactions", "read", date="2030-03-15"))
        self.assertTrue(scopes.allows(grant, "transactions", "read", date=date(2030, 1, 1)))
        self.assertTrue(scopes.allows(grant, "transactions", "read", date=datetime(2030, 6, 30, 23, 0, tzinfo=timezone.utc)))
        self.assertFalse(scopes.allows(grant, "transactions", "read", date="2030-07-01"))
        self.assertFalse(scopes.allows(grant, "transactions", "read", date="2029-12-31"))
        self.assertFalse(scopes.allows(grant, "transactions", "read"))
        self.assertFalse(scopes.allows(grant, "transactions", "read", date="not a date"))
        only_to = scopes.Grant.of(scopes.Scope("transactions", "read", date_to="2030-06-30"))
        self.assertTrue(scopes.allows(only_to, "transactions", "read", date="2001-01-01"))
        only_from = scopes.Grant.of(scopes.Scope("transactions", "read", date_from="2030-01-01"))
        self.assertTrue(scopes.allows(only_from, "transactions", "read", date="2099-01-01"))

    def test_account_and_date_filters_combine(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", accounts=("acc_chk",), date_from="2030-01-01"))
        self.assertTrue(scopes.allows(grant, "transactions", "read", account="acc_chk", date="2030-02-02"))
        self.assertFalse(scopes.allows(grant, "transactions", "read", account="acc_card", date="2030-02-02"))
        self.assertFalse(scopes.allows(grant, "transactions", "read", account="acc_chk", date="2029-02-02"))

    def test_views_follow_the_grant(self):
        every = scopes.Grant.of(*[(dt, mode) for dt in scopes.DATA_TYPES for mode in scopes.MODES])
        for mode in scopes.MODES:
            with self.subTest(mode=mode):
                self.assertTrue(scopes.allows(every, "views", mode))
                self.assertTrue(scopes.allows(every, "views", mode, account="acc_chk", date="2030-01-01"))
        read_only = scopes.Grant.of(("views", "read"))
        self.assertTrue(scopes.allows(read_only, "views", "read"))
        self.assertFalse(scopes.allows(read_only, "views", "write"))
        self.assertFalse(scopes.allows(scopes.Grant.of(("accounts", "read")), "views", "read"))
        self.assertTrue(scopes.allows(every, "receipts", "write"))

    def test_redaction_defaults_to_masked_and_can_be_full(self):
        grant = scopes.Grant.of(scopes.Scope("accounts", "read"), scopes.Scope("transactions", "read", redaction="full"))
        self.assertEqual(scopes.redaction_for(grant, "accounts", "read"), "masked")
        self.assertEqual(scopes.redaction_for(grant, "transactions", "read"), "full")
        self.assertIsNone(scopes.redaction_for(grant, "receipts", "read"))
        self.assertEqual(scopes.redaction_for(scopes.Grant.of(("accounts", "read")), "accounts", "read"), "masked")
        odd = scopes.Grant.of(scopes.Scope("accounts", "read", redaction="none"))
        self.assertEqual(scopes.redaction_for(odd, "accounts", "read"), "masked")

    def test_a_legacy_pair_grant_is_unrestricted(self):
        grant = scopes.Grant(allowed=frozenset({("transactions", "read")}))
        self.assertTrue(scopes.allows(grant, "transactions", "read"))
        self.assertTrue(scopes.allows(grant, "transactions", "read", account="acc_chk", date="2030-01-01"))
        self.assertFalse(scopes.allows(grant, "transactions", "write"))

    def test_scopes_round_trip_through_json(self):
        grant = scopes.Grant.of(scopes.Scope("transactions", "read", accounts=("acc_chk",), date_from="2030-01-01",
                                             date_to="2030-12-31", redaction="full"), ("bills", "write"))
        again = scopes.from_json(scopes.to_json(grant))
        self.assertEqual(again.scopes, grant.scopes)
        self.assertTrue(scopes.allows(again, "transactions", "read", account="acc_chk", date="2030-06-01"))
        self.assertEqual(scopes.from_json("").scopes, ())
        with self.assertRaises(scopes.ScopeError):
            scopes.from_json('{"nope": 1}')
        with self.assertRaises(scopes.ScopeError):
            scopes.from_json("[1, 2, 3]")

    def test_meta_access_is_refused(self):
        for meta in scopes.META_TYPES:
            with self.subTest(meta=meta):
                with self.assertRaises(PermissionError):
                    scopes.guard_meta(meta)
                self.assertFalse(scopes.allows(scopes.Grant.of((meta, "read")), meta, "read"))
                self.assertFalse(scopes.allows(scopes.Grant.of((meta, "write")), meta, "write"))
        self.assertEqual(scopes.guard_meta("transactions"), "transactions")


class TokenStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = hubdb.open_hub(Path(self.tmp.name) / "hub.sqlite")

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def test_issue_returns_the_raw_token_once_and_stores_only_its_hash(self):
        made = tokens.issue(self.hub, "laptop", [("transactions", "read")], 30)
        raw = made["token"]
        self.assertTrue(raw.startswith("mha_"))
        self.assertGreater(len(raw), 32)
        self.assertTrue(made["shown_once"])
        row = self.hub.execute("SELECT token_hash, scopes_json FROM agent_tokens WHERE id=?", (made["id"],)).fetchone()
        self.assertEqual(row["token_hash"], hashlib.sha256(raw.encode()).hexdigest())
        dump = " ".join(str(value) for line in self.hub.execute("SELECT * FROM agent_tokens") for value in tuple(line))
        self.assertNotIn(raw, dump)
        self.assertNotIn(raw.replace("mha_", ""), dump)
        self.assertEqual(scopes.from_json(row["scopes_json"]).scopes, made["scopes"].scopes)

    def test_two_tokens_never_share_a_secret(self):
        a = tokens.issue(self.hub, "phone", [("transactions", "read")], 30)
        b = tokens.issue(self.hub, "tablet", [("transactions", "read")], 30)
        self.assertNotEqual(a["token"], b["token"])
        self.assertNotEqual(self.hub.execute("SELECT token_hash FROM agent_tokens WHERE id=?", (a["id"],)).fetchone()[0],
                            self.hub.execute("SELECT token_hash FROM agent_tokens WHERE id=?", (b["id"],)).fetchone()[0])

    def test_verify_round_trips_scopes_and_stamps_last_used(self):
        made = tokens.issue(self.hub, "phone", scopes.Grant.of(scopes.Scope("transactions", "read", accounts=("acc_chk",))), 7)
        self.assertIsNone(self.hub.execute("SELECT last_used_at FROM agent_tokens WHERE id=?", (made["id"],)).fetchone()[0])
        seen = tokens.verify(self.hub, made["token"])
        self.assertEqual(seen["id"], made["id"])
        self.assertEqual(seen["label"], "phone")
        self.assertTrue(scopes.allows(seen["scopes"], "transactions", "read", account="acc_chk"))
        self.assertFalse(scopes.allows(seen["scopes"], "transactions", "read", account="acc_card"))
        self.assertIsNotNone(seen["last_used_at"])
        stored = self.hub.execute("SELECT last_used_at FROM agent_tokens WHERE id=?", (made["id"],)).fetchone()[0]
        self.assertEqual(stored, seen["last_used_at"])
        for junk in (None, "", "mha_nope", 42, made["token"] + "x"):
            self.assertIsNone(tokens.verify(self.hub, junk), junk)

    def test_expiry_and_no_expiry(self):
        made = tokens.issue(self.hub, "phone", [("transactions", "read")], 30)
        self.assertGreater(made["expires_at"], made["created_at"])
        self.assertIsNotNone(tokens.verify(self.hub, made["token"]))
        self.hub.execute("UPDATE agent_tokens SET expires_at=? WHERE id=?", ("2000-01-01T00:00:00+00:00", made["id"]))
        self.assertIsNone(tokens.verify(self.hub, made["token"]))
        forever = tokens.issue(self.hub, "server", [("transactions", "read")], None)
        self.assertIsNone(forever["expires_at"])
        self.assertIsNotNone(tokens.verify(self.hub, forever["token"]))

    def test_bad_issue_input_is_refused(self):
        for ttl in (0, -1, True, "30"):
            with self.subTest(ttl=ttl):
                with self.assertRaises(ValueError):
                    tokens.issue(self.hub, "phone", [("transactions", "read")], ttl)
        for label in ("", "   ", None, "x" * (tokens.LABEL_MAX + 1)):
            with self.subTest(label=label):
                with self.assertRaises(ValueError):
                    tokens.issue(self.hub, label, [("transactions", "read")], 30)
        with self.assertRaises(PermissionError):
            tokens.issue(self.hub, "phone", [("audit", "read")], 30)

    def test_issue_validates_and_normalises_every_scope(self):
        seed_owner_state(self.hub)
        made_view = tokens.issue(self.hub, "views", [("views", "read")], 30)
        self.assertEqual(made_view["scopes"].scopes[0].data_type, "views")
        with self.assertRaises(scopes.ScopeError):
            tokens.issue(self.hub, "unknown", [("secrets", "read")], 30)
        with self.assertRaises(scopes.ScopeError):
            tokens.issue(self.hub, "compact", [{"data_type": "transactions", "mode": "read", "date_to": "20300331"}], 30)
        with self.assertRaises(PermissionError):
            tokens.issue(self.hub, "meta", [("audit", "read")], 30)
        made = tokens.issue(self.hub, "window", [{"data_type": "transactions", "mode": "read",
                                                  "date_from": "2030-01-01", "date_to": "2030-06-30"}], 30)
        self.assertEqual((made["scopes"].scopes[0].date_from, made["scopes"].scopes[0].date_to),
                         ("2030-01-01", "2030-06-30"))

    def test_revoke_stops_verification_and_keeps_the_first_stamp(self):
        made = tokens.issue(self.hub, "phone", [("transactions", "read")], 30)
        self.assertIsNotNone(tokens.verify(self.hub, made["token"]))
        first = tokens.revoke(self.hub, made["id"])
        self.assertIsNotNone(first["revoked_at"])
        self.assertIsNone(tokens.verify(self.hub, made["token"]))
        second = tokens.revoke(self.hub, made["id"])
        self.assertEqual(second["revoked_at"], first["revoked_at"])
        with self.assertRaises(KeyError):
            tokens.revoke(self.hub, 9999)

    def test_list_never_leaks_hashes_or_secrets(self):
        tokens.issue(self.hub, "phone", [("transactions", "read")], 30)
        tokens.issue(self.hub, "laptop", [("accounts", "read")], 30)
        items = tokens.list(self.hub)
        self.assertEqual([i["label"] for i in items], ["phone", "laptop"])
        for item in items:
            self.assertNotIn("token_hash", item)
            self.assertNotIn("token", item)
            self.assertIsInstance(item["scopes"], scopes.Grant)
            self.assertIsNone(item["last_used_at"])


class AuditLocking(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "hub.sqlite"
        self.hub = hubdb.open_hub(self.path)
        seed_owner_state(self.hub)

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def test_record_retries_while_another_process_holds_the_write_lock(self):
        self.hub.execute("PRAGMA busy_timeout=0")
        marker = Path(self.tmp.name) / "locked"
        script = (
            "import pathlib,sqlite3,sys,time\n"
            "conn=sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "conn.execute('PRAGMA busy_timeout=0')\n"
            "conn.execute('BEGIN IMMEDIATE')\n"
            "pathlib.Path(sys.argv[2]).write_text('locked')\n"
            "time.sleep(0.2)\n"
            "conn.execute('COMMIT')\n"
            "conn.close()\n"
        )
        child = subprocess.Popen([sys.executable, "-c", script, str(self.path), str(marker)])
        try:
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertTrue(marker.exists())
            made = audit.record(self.hub, 1, "locked", "transactions", "read", True, 1)
        finally:
            child.wait(timeout=10)
        self.assertEqual(made["id"], 1)
        self.assertEqual(self.hub.execute("SELECT count(*) FROM agent_audit").fetchone()[0], 1)
        self.assertTrue(audit.verify_chain(self.hub))


class AuditChain(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = hubdb.open_hub(Path(self.tmp.name) / "hub.sqlite")
        self.base = datetime(2030, 6, 15, 12, 0, tzinfo=timezone.utc)

    def tearDown(self):
        self.hub.close()
        self.tmp.cleanup()

    def rows(self):
        return [dict(r) for r in self.hub.execute("SELECT * FROM agent_audit ORDER BY id")]

    def test_the_table_has_no_place_for_a_data_value(self):
        columns = [r[1] for r in self.hub.execute("PRAGMA table_info(agent_audit)")]
        self.assertEqual(columns, list(audit.COLUMNS))
        self.assertNotIn("value", columns)
        self.assertNotIn("payload", columns)

    def test_a_chain_verifies_and_links_each_row(self):
        audit.record(self.hub, 1, "list_transactions", "transactions", "read", True, 12)
        audit.record(self.hub, 1, "put_budget", "budgets", "write", True, 1, write_ref="budget:2030-06")
        audit.record(self.hub, 2, "list_transactions", "transactions", "read", False, 0)
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["id"] for r in rows], [1, 2, 3])
        self.assertEqual(rows[0]["prev_hash"], audit.GENESIS)
        self.assertEqual(rows[1]["prev_hash"], rows[0]["row_hash"])
        self.assertEqual(rows[2]["prev_hash"], rows[1]["row_hash"])
        self.assertEqual(rows[2]["allowed"], 0)
        self.assertEqual(rows[1]["write_ref"], "budget:2030-06")
        self.assertTrue(audit.verify_chain(self.hub))
        self.assertEqual(audit.head(self.hub), rows[-1]["row_hash"])

    def test_an_empty_chain_verifies(self):
        self.assertTrue(audit.verify_chain(self.hub))
        self.assertEqual(audit.head(self.hub), audit.GENESIS)

    def test_rows_without_a_state_row_do_not_verify(self):
        seed_owner_state(self.hub)
        audit.record(self.hub, 1, "orphan", "transactions", "read", True, 1)
        self.hub.execute("DELETE FROM settings WHERE key=?", (audit.STATE_KEY,))
        self.assertFalse(audit.verify_chain(self.hub))
        self.hub.execute("DELETE FROM agent_audit")
        self.assertTrue(audit.verify_chain(self.hub))

    def test_tampering_with_a_row_breaks_the_chain(self):
        for tool in ("a", "b", "c"):
            audit.record(self.hub, 1, tool, "transactions", "read", True, 1)
        self.assertTrue(audit.verify_chain(self.hub))
        for statement, args in (("UPDATE agent_audit SET rows=999 WHERE id=2", ()),
                                ("UPDATE agent_audit SET tool='forged' WHERE id=2", ()),
                                ("UPDATE agent_audit SET allowed=0 WHERE id=1", ()),
                                ("UPDATE agent_audit SET row_hash=? WHERE id=2", ("0" * 64,)),
                                ("UPDATE agent_audit SET prev_hash=? WHERE id=3", ("0" * 64,)),
                                ("DELETE FROM agent_audit WHERE id=2", ())):
            with self.subTest(statement=statement):
                before = self.rows()
                self.hub.execute(statement, args)
                self.assertFalse(audit.verify_chain(self.hub))
                self.hub.execute("DELETE FROM agent_audit")
                for r in before:
                    self.hub.execute("INSERT INTO agent_audit VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                     tuple(r[c] for c in audit.COLUMNS))
                self.assertTrue(audit.verify_chain(self.hub))

    def test_record_refuses_bad_input(self):
        with self.assertRaises(ValueError):
            audit.record(self.hub, 1, "", "transactions", "read", True, 1)
        with self.assertRaises(ValueError):
            audit.record(self.hub, 1, "x", "transactions", "read", True, -1)
        with self.assertRaises(ValueError):
            audit.record(self.hub, 1, "x", "transactions", "read", True, True)
        with self.assertRaises(ValueError):
            audit.record(self.hub, 1, "x", "budgets", "write", True, 1, write_ref="z" * (audit.WRITE_REF_MAX + 1))

    def test_prune_keeps_the_chain_verifiable_and_it_continues(self):
        old = self.base - timedelta(days=40)
        with mock.patch.object(audit, "_clock", lambda: old):
            audit.record(self.hub, 1, "old-1", "transactions", "read", True, 5)
            audit.record(self.hub, 1, "old-2", "transactions", "read", True, 5)
        with mock.patch.object(audit, "_clock", lambda: self.base):
            audit.record(self.hub, 1, "new-1", "transactions", "read", True, 5)
            self.assertTrue(audit.verify_chain(self.hub))
            self.assertEqual(audit.prune(self.hub, 30), 2)
            self.assertTrue(audit.verify_chain(self.hub))
            self.assertEqual([r["tool"] for r in self.rows()], ["new-1"])
            self.assertEqual(audit.prune(self.hub, 30), 0)
            self.assertIsNotNone(hubdb.get_setting(self.hub, audit.CHECKPOINT_KEY))
            audit.record(self.hub, 1, "new-2", "transactions", "read", True, 5)
            self.assertTrue(audit.verify_chain(self.hub))
            self.assertEqual([r["tool"] for r in self.rows()], ["new-1", "new-2"])
            self.assertEqual(self.rows()[1]["prev_hash"], self.rows()[0]["row_hash"])

    def test_prune_can_empty_the_chain_and_the_next_row_still_links(self):
        old = self.base - timedelta(days=400)
        with mock.patch.object(audit, "_clock", lambda: old):
            audit.record(self.hub, 1, "ancient", "bills", "read", True, 1)
        with mock.patch.object(audit, "_clock", lambda: self.base):
            self.assertEqual(audit.prune(self.hub, 30), 1)
            self.assertEqual(self.rows(), [])
            self.assertTrue(audit.verify_chain(self.hub))
            checkpoint = hubdb.get_setting(self.hub, audit.CHECKPOINT_KEY)
            audit.record(self.hub, 1, "fresh", "bills", "read", True, 1)
            self.assertTrue(audit.verify_chain(self.hub))
            self.assertIn(checkpoint, hubdb.get_setting(self.hub, audit.CHECKPOINT_KEY))
            self.assertEqual(self.rows()[0]["prev_hash"], json.loads(checkpoint)["hash"])

    def test_prune_refuses_bad_input(self):
        for keep in (-1, True, "30"):
            with self.subTest(keep=keep):
                with self.assertRaises(ValueError):
                    audit.prune(self.hub, keep)
