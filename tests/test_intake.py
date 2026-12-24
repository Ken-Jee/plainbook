from __future__ import annotations

import contextlib
import hashlib
import io
import os
import random
import sqlite3
import stat
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, fixture, hubdb, plugins
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.intake import catalog, parsers, pipeline
from moneyhub_oss.sources import file_source, store as bankstore

CSV_MAP = {"date": "Date", "amount": "Amount", "description": "Description", "id": "Reference"}
TRANSACTION_SQL = ("SELECT transaction_id, account_id, item_id, date, amount_cents, name "
                   "FROM transactions ORDER BY transaction_id")


def make_zip(entries, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def symlink_zip(name: str = "link.csv", target: str = "target.csv") -> bytes:
    buf = io.BytesIO()
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(info, target)
    return buf.getvalue()


def lying_zip(data: bytes) -> bytes:
    blob = bytearray(data)
    at = blob.find(b"PK\x01\x02")
    blob[at + 16:at + 20] = b"XXXX"
    return bytes(blob)


def unsupported_zip(data: bytes) -> bytes:
    blob = bytearray(data)
    at = blob.find(b"PK\x03\x04")
    blob[at + 8:at + 10] = (99).to_bytes(2, "little")
    at = blob.find(b"PK\x01\x02")
    blob[at + 10:at + 12] = (99).to_bytes(2, "little")
    return bytes(blob)


def pdf_bytes(pages: int) -> bytes:
    body = b"".join(b"%d 0 obj << /Type /Page >> endobj\n" % i for i in range(pages))
    return b"%PDF-1.4\n1 0 obj << /Type /Pages /Kids [] >> endobj\n" + body + b"%%EOF\n"


class CatalogCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = hubdb.open_hub(self.root / "hub.sqlite")
        self.cat = catalog.Catalog(self.root / "data", self.conn)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def with_limits(self, **limits) -> catalog.Catalog:
        return catalog.Catalog(self.root / f"data-{len(limits)}-{sorted(limits.items())}", self.conn,
                               catalog.Limits(**limits))

    def test_the_schema_has_the_intake_table(self):
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(intake_files)")]
        self.assertEqual(cols, ["sha", "original_name", "size", "mime", "added_at", "parser", "parser_version",
                                "status", "error", "parent_sha", "rows"])
        self.assertGreaterEqual(hubdb.HEAD, 13)

    def test_add_dedupes_bytes_and_paths_and_keeps_names_in_the_db(self):
        blob = b"Date,Description,Amount\n2030-01-01,Bean Cafe,-4.25\n"
        sha = self.cat.add(blob, "first.csv")
        path = self.root / "second.csv"
        path.write_bytes(blob)
        self.assertEqual(self.cat.add(path, "second.csv"), sha)
        entry = self.cat.entry(sha)
        self.assertEqual((entry["original_name"], entry["size"], entry["mime"], entry["status"]),
                         ("first.csv", len(blob), "text/csv", "new"))
        self.assertEqual(self.conn.execute("SELECT count(*) FROM intake_files").fetchone()[0], 1)
        self.assertEqual(self.cat.get(sha).read_bytes(), blob)

    def test_the_store_is_private_and_named_by_content(self):
        sha = self.cat.add(b"x\n", "one.csv")
        self.assertEqual(sorted(p.name for p in self.cat.files.iterdir()), [sha])
        for folder in (self.cat.root, self.cat.files, self.cat.extracted):
            self.assertEqual(folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(self.cat.get(sha).stat().st_mode & 0o777, 0o600)

    def test_a_file_over_the_size_limit_is_refused(self):
        self.assertEqual(catalog.Limits().max_bytes, 25 * 1024 * 1024)
        cfg = Config(data_dir=self.root, intake_max_mb=2)
        self.assertEqual(catalog.Limits.from_config(cfg).max_bytes, 2 * 1024 * 1024)
        small = self.with_limits(max_bytes=10)
        with self.assertRaises(catalog.LimitExceeded) as cm:
            small.add(b"x" * 11, "big.csv")
        self.assertIn("larger than 10 bytes", str(cm.exception))

    def test_the_extension_allowlist_refuses_other_types(self):
        with self.assertRaises(catalog.UnsupportedFile) as cm:
            self.cat.add(b"x", "notes.md")
        self.assertIn("not allowed", str(cm.exception))
        self.assertIn("csv", str(cm.exception))
        with self.assertRaises(catalog.UnsupportedFile):
            self.cat.add(b"x", "no-extension")

    def test_a_pdf_over_the_page_limit_is_refused(self):
        self.cat.add(pdf_bytes(2), "two.pdf")
        small = self.with_limits(max_pdf_pages=2)
        with self.assertRaises(catalog.LimitExceeded) as cm:
            small.add(pdf_bytes(3), "three.pdf")
        self.assertIn("3 pages", str(cm.exception))
        bad = self.with_limits(max_pdf_pages=2)
        with self.assertRaises(catalog.UnsupportedFile):
            bad.add(b"not a pdf", "liar.pdf")

    def test_a_zip_over_the_entry_limit_is_refused(self):
        data = make_zip([(f"{i}.csv", b"x") for i in range(3)])
        with self.assertRaises(catalog.LimitExceeded) as cm:
            self.with_limits(max_zip_entries=2).add(data, "many.zip")
        self.assertIn("3 entries", str(cm.exception))

    def test_a_zip_over_the_total_uncompressed_limit_is_refused(self):
        rand = random.Random(11)
        data = make_zip([("a.csv", rand.randbytes(400_000)), ("b.csv", rand.randbytes(400_000))])
        with self.assertRaises(catalog.LimitExceeded) as cm:
            self.with_limits(max_zip_bytes=600_000).add(data, "total.zip")
        self.assertIn("expands to", str(cm.exception))

    def test_a_zip_bomb_is_refused_by_its_ratio(self):
        data = make_zip([("bomb.csv", b"\0" * (2 * 1024 * 1024))])
        with self.assertRaises(catalog.LimitExceeded) as cm:
            self.cat.add(data, "bomb.zip")
        self.assertIn("compresses", str(cm.exception))

    def test_a_traversal_or_absolute_zip_entry_is_refused(self):
        for name, words in (("../evil.csv", "climbs out"), ("/etc/evil.csv", "absolute")):
            with self.subTest(name=name):
                with self.assertRaises(catalog.UnsafeArchive) as cm:
                    catalog.extract_zip(make_zip([(name, b"x")]), self.root / "extract")
                self.assertIn(words, str(cm.exception))
                self.assertFalse((self.root / "extract").exists())

    def test_a_symlink_zip_entry_is_refused(self):
        with self.assertRaises(catalog.UnsafeArchive) as cm:
            catalog.extract_zip(symlink_zip(), self.root / "extract")
        self.assertIn("symlink", str(cm.exception))

    def test_a_zip_whose_sizes_lie_is_an_unsafe_archive(self):
        data = lying_zip(make_zip([("one.csv", b"alpha" * 200)]))
        sha = self.cat.add(data, "liar.zip")
        with self.assertRaises(catalog.UnsafeArchive) as cm:
            self.cat.extract(sha)
        self.assertIn("zip", str(cm.exception))

    def test_a_zip_with_an_unknown_compression_method_is_an_unsafe_archive(self):
        data = unsupported_zip(make_zip([("one.csv", b"alpha")]))
        sha = self.cat.add(data, "method99.zip")
        with self.assertRaises(catalog.UnsafeArchive) as cm:
            self.cat.extract(sha)
        self.assertIn("zip", str(cm.exception))

    def test_the_zip_probe_swallows_a_parser_error(self):
        for error in (NotImplementedError, RuntimeError):
            with self.subTest(error=error.__name__):
                with mock.patch("moneyhub_oss.intake.pipeline.zipfile.is_zipfile", side_effect=error("99")):
                    self.assertFalse(pipeline._is_zip(self.root / "method99.zip"))

    def test_extract_zip_names_every_file_by_its_sha(self):
        data = make_zip([("one.csv", b"alpha"), ("two.csv", b"beta")])
        sha = self.cat.add(data, "pack.zip")
        got = self.cat.extract(sha)
        self.assertEqual(got, [hashlib.sha256(b"alpha").hexdigest(), hashlib.sha256(b"beta").hexdigest()])
        out = self.cat.extracted / sha
        self.assertEqual(out.stat().st_mode & 0o777, 0o700)
        for name in got:
            self.assertEqual((out / name).read_bytes(), b"alpha" if name == got[0] else b"beta")
            self.assertEqual((out / name).stat().st_mode & 0o777, 0o600)


class ParserCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.registry = parsers.registry_for()

    def tearDown(self):
        self.tmp.cleanup()

    def test_detect_picks_the_right_parser(self):
        cases = (("csv", fixture.write_csv, "csv_bank"), ("ofx", fixture.write_ofx, "ofx"),
                 ("qfx", fixture.write_qfx, "qfx"))
        for suffix, writer, expected in cases:
            with self.subTest(suffix=suffix):
                path = writer(self.root / f"statement.{suffix}")
                self.assertEqual(self.registry.best(path).name, expected)

    def test_an_unknown_file_has_no_parser(self):
        unknown = self.root / "mystery.csv"
        unknown.write_text("Who,What\nx,y\n")
        other = self.root / "notes.txt"
        other.write_text("hello")
        self.assertIsNone(self.registry.best(unknown))
        self.assertIsNone(self.registry.best(other))

    def test_confidence_below_one_half_is_not_a_match(self):
        class Low:
            name = "low"
            version = "1"

            def detect(self, path):
                return 0.49

            def parse(self, path):
                raise AssertionError("not called")

        self.registry.register(Low())
        self.assertIsNone(self.registry.best(self.root / "anything"))
        with self.assertRaises(ValueError):
            self.registry.register(Low())

    def test_a_plugin_module_can_register_a_parser(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "mhp_intake_parser.py").write_text(
                "class P:\n"
                "    name = 'plug'\n"
                "    version = '1'\n"
                "    def detect(self, path):\n"
                "        return 1.0\n"
                "    def parse(self, path):\n"
                "        raise RuntimeError('not called')\n"
                "\n"
                "def register(r):\n"
                "    r.add_parser(P())\n")
            sys.path.insert(0, d)
            try:
                registry = plugins.load("mhp_intake_parser")
            finally:
                sys.path.remove(d)
                for name in [m for m in sys.modules if m.startswith("mhp_intake_parser")]:
                    del sys.modules[name]
        self.assertEqual(registry.errors, [])
        self.assertIn("plug", parsers.registry_for(registry).names())


class IngestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        self.env.start()
        for name in (file_source.FILE_NAME, file_source.FORMAT_NAME, file_source.MAP_NAME,
                     file_source.ACCOUNT_NAME, file_source.INSTITUTION_NAME, "MONEYHUB_PLUGINS"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def config(self, tag: str) -> Config:
        cfg = Config(bank_db=self.root / tag / bankstore.DB_NAME, data_dir=self.root / tag,
                     pin=None, no_auth=True, port=0)
        cfg.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        return cfg

    def hub_for(self, tag: str):
        cfg = self.config(tag)
        fixture.build(cfg.bank_db)
        return cfg, Hub(cfg)

    @staticmethod
    def bank_rows(path: Path, sql: str = TRANSACTION_SQL) -> list[tuple]:
        st = bankstore.Store(path.parent, name=path.name)
        try:
            return [tuple(r) for r in st.db.execute(sql).fetchall()]
        finally:
            st.close()

    @staticmethod
    def intake_rows(cfg: Config) -> list[dict]:
        conn = sqlite3.connect(cfg.hub_db)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute("SELECT * FROM intake_files").fetchall()]
        finally:
            conn.close()

    def parity(self, fmt: str, writer, mapping=None):
        fcfg, pcfg = self.config(f"file-{fmt}"), self.config(f"pipe-{fmt}")
        fixture.build(fcfg.bank_db)
        fixture.build(pcfg.bank_db)
        path = writer(self.root / f"statement.{fmt}")
        src = file_source.FileSource(path=path, fmt=fmt, mapping=mapping, account=fixture.IMPORT_ACCOUNT,
                                     institution=fixture.IMPORT_BANK)
        self.assertEqual(src.sync(fcfg), {"added": 3, "modified": 0, "removed": 0})
        hub = Hub(pcfg)
        try:
            got = pipeline.ingest(hub, path, account=fixture.IMPORT_ACCOUNT, institution=fixture.IMPORT_BANK)
        finally:
            hub.close()
        self.assertEqual((got["status"], got["added"], got["transactions"]), ("loaded", 3, 3))
        self.assertEqual(self.bank_rows(fcfg.bank_db), self.bank_rows(pcfg.bank_db))

    def test_csv_ofx_and_qfx_load_the_same_rows_as_the_file_source(self):
        cases = (("csv", fixture.write_csv, CSV_MAP), ("ofx", fixture.write_ofx, None),
                 ("qfx", fixture.write_qfx, None))
        for fmt, writer, mapping in cases:
            with self.subTest(fmt=fmt):
                self.parity(fmt, writer, mapping)

    def test_ofx_currency_reaches_the_balance_and_conflicts_stop_before_writes(self):
        path = self.root / "euro.ofx"
        path.write_text(fixture._ofx().replace("CURDEF>USD", "CURDEF>EUR"))
        cfg, hub = self.hub_for("euro")
        self.addCleanup(hub.close)
        self.assertEqual(pipeline.ingest(hub, path)["status"], "loaded")
        direct = self.config("direct")
        file_source.FileSource(path=path).sync(direct)
        for bank in (cfg.bank_db, direct.bank_db):
            self.assertEqual(self.bank_rows(bank, "SELECT DISTINCT b.currency, t.currency FROM balances b "
                                             "JOIN transactions t USING(account_id) WHERE t.item_id LIKE 'imp_%'"),
                             [("EUR", "EUR")])
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            file_source.FileSource(path=path, currency="USD").sync(self.config("conflict"))
        path.write_text(fixture._ofx())
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            file_source.FileSource(path=path).sync(direct)
        self.assertEqual(self.bank_rows(direct.bank_db, "SELECT currency FROM balances"), [("EUR",)])

    def test_currency_column_and_amount_signs_cannot_silently_become_dollars(self):
        parser = parsers.CsvBankParser()
        path = self.root / "cash.csv"
        path.write_text("Date,Description,Amount,Currency\n2030-06-01,Coffee,-4,EUR\n")
        self.assertEqual(parser.parse(path).currency, "EUR")
        path.write_text(path.read_text() + "2030-06-02,Tea,-3,USD\n")
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            parser.parse(path)
        path.write_text("Date,Description,Amount\n2030-06-01,Coffee,-€4\n")
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            parser.parse(path)

    @mock.patch.dict(os.environ, MONEYHUB_TODAY="2030-12-31")  # after the made-up charges, so totals count them
    def test_non_dollar_accounts_never_enter_dollar_totals(self):
        from moneyhub_oss.agents.query import AgentInputError, Query
        from moneyhub_oss.agents.scopes import Grant, Scope

        for currency in ("EUR", "ZZZ", None, "USD"):
            with self.subTest(currency=currency):
                cfg = self.config(f"mixed-{currency}")
                path = self.root / "mixed.ofx"
                for code in ("EUR", "USD"):
                    path.write_text(fixture._ofx().replace("CURDEF>USD", "CURDEF>" + code)
                                    .replace(fixture.IMPORT_ACCOUNT, code).replace("1200.00", "100.00"))
                    file_source.FileSource(path=path).sync(cfg)
                with sqlite3.connect(cfg.bank_db) as db:
                    db.execute("UPDATE accounts SET type='depository',subtype='checking'")
                    changed = db.execute("UPDATE balances SET currency=? WHERE account_id IN "
                                         "(SELECT account_id FROM transactions WHERE currency='EUR')", (currency,))
                    self.assertEqual(changed.rowcount, 1)
                db.close()
                hub = Hub(cfg)
                try:
                    data = hub.data()
                    self.assertEqual(hub.accounts()["net_worth"]["total_cents"], 10000)
                    self.assertEqual(data["safe"]["available_cents"], 10000)
                    self.assertEqual({t["currency"] for t in data["txns"]}, {"USD"})
                    self.assertEqual(hub.meta()["currency_excluded_count"], 1)
                    query = Query(hub, Grant.of(Scope("transactions", "read", redaction="full")))
                    self.assertEqual(query.transaction_summary()["count"], len(data["txns"]), "totals leave the euro account out")
                    euro = next(a["account_id"] for a in data["accounts"] if a.get("currency_excluded"))
                    with self.assertRaisesRegex(AgentInputError, "USD"):
                        query.transaction_summary(euro)
                finally:
                    hub.close()

    def test_re_ingesting_the_same_file_is_a_no_op(self):
        cfg, hub = self.hub_for("again")
        path = fixture.write_csv(self.root / "statement.csv")
        try:
            first = pipeline.ingest(hub, path, account=fixture.IMPORT_ACCOUNT, institution=fixture.IMPORT_BANK)
            second = pipeline.ingest(hub, path, account=fixture.IMPORT_ACCOUNT, institution=fixture.IMPORT_BANK)
        finally:
            hub.close()
        self.assertEqual((first["status"], first["added"], first["duplicate"]), ("loaded", 3, False))
        self.assertEqual((second["status"], second["added"], second["duplicate"]), ("loaded", 0, True))
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(3,)])
        rows = self.intake_rows(cfg)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["parser"]), ("loaded", "csv_bank"))

    def test_ingest_parses_the_catalogued_bytes_not_the_user_path(self):
        cfg, hub = self.hub_for("swap")
        path = self.root / "statement.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
        original = path.read_bytes()
        real_add = catalog.Catalog.add

        def add(self, source, original_name, parent_sha=None):
            sha = real_add(self, source, original_name, parent_sha)
            path.write_text("Date,Description,Amount\n2030-07-09,Corner Shop,-9.50\n")
            return sha

        try:
            with mock.patch.object(catalog.Catalog, "add", add):
                got = pipeline.ingest(hub, path, account=fixture.IMPORT_ACCOUNT,
                                      institution=fixture.IMPORT_BANK)
        finally:
            hub.close()
        self.assertEqual(got["status"], "loaded")
        self.assertEqual(got["sha"], hashlib.sha256(original).hexdigest())
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT name, amount_cents, date FROM transactions "
                                                    "WHERE item_id LIKE 'imp_%'"),
                         [("Bean Cafe", 425, "2030-06-02")])

    def test_an_unknown_file_is_recorded_as_unsupported(self):
        cfg, hub = self.hub_for("unknown")
        path = self.root / "mystery.csv"
        path.write_text("Who,What\nx,y\n")
        try:
            got = pipeline.ingest(hub, path)
        finally:
            hub.close()
        self.assertEqual((got["status"], got["added"], got["transactions"]), ("unsupported", 0, 0))
        rows = self.intake_rows(cfg)
        self.assertEqual((rows[0]["status"], rows[0]["parser"]), ("unsupported", None))
        self.assertIn("no parser", rows[0]["error"])
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(0,)])

    def test_a_broken_statement_is_recorded_as_failed(self):
        cfg, hub = self.hub_for("broken")
        path = self.root / "broken.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n2030-06-03,Broken,nope\n")
        try:
            got = pipeline.ingest(hub, path)
        finally:
            hub.close()
        self.assertEqual(got["status"], "failed")
        rows = self.intake_rows(cfg)
        self.assertEqual(rows[0]["status"], "failed")
        self.assertIn("row 3", rows[0]["error"])
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(0,)])

    def test_a_zip_is_expanded_and_every_entry_is_ingested(self):
        cfg, hub = self.hub_for("zip")
        one = b"Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n"
        two = b"Date,Description,Amount\n2030-07-02,Corner Shop,-9.50\n"
        path = self.root / "pack.zip"
        path.write_bytes(make_zip([("one.csv", one), ("two.csv", two)]))
        try:
            got = pipeline.ingest(hub, path, account=fixture.IMPORT_ACCOUNT, institution=fixture.IMPORT_BANK)
        finally:
            hub.close()
        self.assertEqual((got["status"], got["added"], got["transactions"]), ("loaded", 2, 2))
        self.assertEqual([e["status"] for e in got["entries"]], ["loaded", "loaded"])
        rows = self.intake_rows(cfg)
        self.assertEqual(len(rows), 3)
        zip_row = [r for r in rows if r["mime"] == "application/zip"][0]
        children = [r for r in rows if r["parent_sha"]]
        self.assertEqual(len(children), 2)
        self.assertEqual({r["parent_sha"] for r in children}, {zip_row["sha"]})
        self.assertEqual({r["original_name"] for r in children}, {"one.csv", "two.csv"})
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(2,)])

    def test_a_nested_zip_is_refused(self):
        cfg, hub = self.hub_for("nested")
        inner = make_zip([("inner.csv", b"Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")])
        path = self.root / "nested.zip"
        path.write_bytes(make_zip([("inner.zip", inner)]))
        try:
            got = pipeline.ingest(hub, path)
        finally:
            hub.close()
        self.assertEqual(got["status"], "failed")
        self.assertEqual(len(got["refused"]), 1)
        self.assertIn("nested zip", got["refused"][0])
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(0,)])
        rows = self.intake_rows(cfg)
        child = [r for r in rows if r["parent_sha"]][0]
        self.assertEqual((child["status"], child["original_name"]), ("failed", "inner.zip"))

    def test_an_entry_the_catalog_refuses_is_counted_and_the_rest_still_load(self):
        cfg, hub = self.hub_for("mixed")
        path = self.root / "mixed.zip"
        path.write_bytes(make_zip([("notes.md", b"hello"),
                                   ("one.csv", b"Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")]))
        try:
            got = pipeline.ingest(hub, path, account="checking")
        finally:
            hub.close()
        self.assertEqual((got["status"], got["transactions"]), ("loaded", 1))
        self.assertEqual(len(got["refused"]), 1)
        self.assertIn("not allowed", got["refused"][0])
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(1,)])

    def test_a_failed_file_is_retried_from_the_catalog(self):
        cfg, hub = self.hub_for("retry")
        path = self.root / "broken.csv"
        path.write_text("Date,Description,Amount\n2030-06-03,Broken,nope\n")
        try:
            first = pipeline.ingest(hub, path)
            self.assertEqual(first["status"], "failed")
            sha = first["sha"]
            conn = sqlite3.connect(cfg.hub_db)
            conn.row_factory = sqlite3.Row
            try:
                cat = catalog.Catalog(cfg.data_dir, conn)
                cat.get(sha).write_bytes(b"Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
            finally:
                conn.close()
            again = pipeline.retry(hub, sha, account="checking")
        finally:
            hub.close()
        self.assertEqual((again["status"], again["added"], again["transactions"]), ("loaded", 1, 1))
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(1,)])
        rows = self.intake_rows(cfg)
        self.assertEqual(rows[0]["status"], "loaded")
        self.assertIsNone(rows[0]["error"])

    def test_a_loaded_file_is_not_retried(self):
        cfg, hub = self.hub_for("retry-loaded")
        path = fixture.write_csv(self.root / "statement.csv")
        try:
            first = pipeline.ingest(hub, path, account=fixture.IMPORT_ACCOUNT, institution=fixture.IMPORT_BANK)
            again = pipeline.retry(hub, first["sha"])
        finally:
            hub.close()
        self.assertEqual((first["status"], first["added"]), ("loaded", 3))
        self.assertEqual((again["status"], again["added"], again["duplicate"]), ("loaded", 0, True))
        self.assertEqual(self.bank_rows(cfg.bank_db, "SELECT count(*) FROM transactions WHERE item_id LIKE 'imp_%'"),
                         [(3,)])

    def test_an_unknown_sha_is_refused(self):
        cfg, hub = self.hub_for("retry-unknown")
        try:
            with self.assertRaises(catalog.IntakeError) as cm:
                pipeline.retry(hub, "0" * 64)
        finally:
            hub.close()
        self.assertIn("no catalogued file", str(cm.exception))

    def test_the_cli_retries_a_failed_file_by_sha(self):
        data = self.root / "cli-retry"
        path = self.root / "broken.csv"
        path.write_text("Date,Description,Amount\n2030-06-03,Broken,nope\n")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(data)}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", str(path)])
            self.assertEqual(code, 1, out.getvalue())
            conn = sqlite3.connect(data / "hub.sqlite")
            try:
                sha = conn.execute("SELECT sha FROM intake_files").fetchone()[0]
            finally:
                conn.close()
            conn = sqlite3.connect(data / "hub.sqlite")
            conn.row_factory = sqlite3.Row
            try:
                cat = catalog.Catalog(data, conn)
                cat.get(sha).write_bytes(b"Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
            finally:
                conn.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", "--retry", sha, "--account", "checking"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertIn("loaded=1", out.getvalue())

    def test_the_cli_flags_set_the_account_the_bank_and_the_currency(self):
        path = self.root / "statement.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
        data = self.root / "cli-flags"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(data)}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", "--account", "acc_cli", "--institution", "Cli Bank",
                                 "--currency", "GBP", str(path)])
        self.assertEqual(code, 0, err.getvalue())
        st = bankstore.Store(data, name=bankstore.DB_NAME)
        try:
            txn = st.db.execute("SELECT account_id, currency FROM transactions").fetchone()
            item = st.db.execute("SELECT institution_name FROM items").fetchone()
        finally:
            st.close()
        expected = "file_" + hashlib.sha256(b"Cli Bank\0acc_cli").hexdigest()
        self.assertEqual(tuple(txn), (expected, "GBP"))
        self.assertEqual(item[0], "Cli Bank")

    def test_the_cli_institution_flag_wins_over_the_ofx_org(self):
        path = self.root / "statement.ofx"
        path.write_text(fixture._ofx())
        data = self.root / "cli-ofx"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(data)}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", "--institution", "Cli Bank", str(path)])
        self.assertEqual(code, 0, err.getvalue())
        st = bankstore.Store(data, name=bankstore.DB_NAME)
        try:
            item = st.db.execute("SELECT institution_name FROM items").fetchone()
            txn = st.db.execute("SELECT account_id, currency FROM transactions").fetchone()
        finally:
            st.close()
        self.assertEqual(item[0], "Cli Bank")
        expected = "file_" + hashlib.sha256(f"Cli Bank\0{fixture.IMPORT_ACCOUNT}".encode()).hexdigest()
        self.assertEqual(tuple(txn), (expected, "USD"))

    def test_the_ofx_org_names_the_bank_when_no_flag_is_given(self):
        path = self.root / "statement.ofx"
        path.write_text(fixture._ofx())
        data = self.root / "cli-org"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(data)}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", str(path)])
        self.assertEqual(code, 0, err.getvalue())
        st = bankstore.Store(data, name=bankstore.DB_NAME)
        try:
            item = st.db.execute("SELECT institution_name FROM items").fetchone()
        finally:
            st.close()
        self.assertEqual(item[0], fixture.IMPORT_BANK)

    def test_the_cli_prints_counts_and_no_row_values(self):
        path = fixture.write_csv(self.root / "statement.csv")
        data = self.root / "cli"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(data)}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", str(path), "--account", "checking"])
        self.assertEqual(code, 0, err.getvalue())
        text = out.getvalue()
        self.assertIn("loaded=1", text)
        self.assertIn("transactions=3", text)
        self.assertNotIn("Bean Cafe", text)

    def test_the_cli_counts_a_refused_file(self):
        path = self.root / "notes.md"
        path.write_text("hello")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.root / "cli-refused")}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", str(path)])
        self.assertEqual(code, 1)
        self.assertIn("refused=1", out.getvalue())
        self.assertIn("not allowed", err.getvalue())

    def test_the_cli_names_a_missing_file_and_says_why_one_failed(self):
        junk = self.root / "junk.csv"
        junk.write_text("hello\n")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.root / "cli-missing")}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", "no-such.csv", str(junk), "--account", "checking"])
        self.assertEqual(code, 1)
        self.assertEqual(err.getvalue(), "STOP: no-such.csv: No such file or directory\n")
        self.assertIn("intake: junk.csv unsupported: no layout Plainbook knows fits this file\n", out.getvalue())

    def test_the_cli_gives_the_true_reason_the_first_time_and_every_time(self):
        for name, args, why in ((("bank.csv"), ["--preset", "signed-amount"], "bank.csv failed: SourceError: file: the CSV has no date column named 'Posting Date'"),
                                (("bank.zip"), ["--preset", "signed-amount"], "bank.zip failed: inside.csv: SourceError: file: the CSV has no date column named 'Posting Date'")):
            path = self.root / name
            text = f"Day,What,Sum\n2030-06-01,{name},-4.50\n".encode()
            path.write_bytes(make_zip([("inside.csv", text)]) if name.endswith("zip") else text)
            for turn in ("first", "second"):
                out = io.StringIO()
                with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.root / "cli-why")}, clear=False), contextlib.redirect_stdout(out):
                    code = cli.main(["intake", str(path), "--account", "checking", *args])
                with self.subTest(name=name, turn=turn):
                    self.assertEqual(code, 1)
                    self.assertEqual([x for x in out.getvalue().splitlines() if " failed: " in x], [f"intake: {why}"])

    def test_the_cli_prints_one_line_for_a_zip_whose_sizes_lie(self):
        path = self.root / "liar.zip"
        path.write_bytes(lying_zip(make_zip([("one.csv", b"alpha" * 200)])))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.root / "cli-liar")}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", str(path)])
        self.assertEqual(code, 1)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        self.assertIn("STOP:", err.getvalue())
        self.assertIn("zip", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
    def test_the_cli_prints_one_line_for_a_zip_with_an_unknown_method(self):
        path = self.root / "method99.zip"
        path.write_bytes(unsupported_zip(make_zip([("one.csv", b"alpha")])))
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_DATA_DIR": str(self.root / "cli-method99")}, clear=False):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(["intake", str(path)])
        self.assertEqual(code, 1)
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)
        self.assertIn("STOP:", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
