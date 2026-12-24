
import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli, fixture, sources
from moneyhub_oss.config import Config
from moneyhub_oss.sources import file_source, store as bankstore

CSV_MAP = {"date": "Date", "amount": "Amount", "description": "Description", "id": "Reference"}
AMOUNTS = {"Bean Cafe": 425, "Payroll": -150000, "Rent": 120000}


class FileCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = Config(bank_db=self.root / "bank" / bankstore.DB_NAME, data_dir=self.root / "data",
                          pin=None, no_auth=True)
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        self.env.start()
        for name in (file_source.FILE_NAME, file_source.FORMAT_NAME, file_source.MAP_NAME,
                     file_source.ACCOUNT_NAME, file_source.INSTITUTION_NAME):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def fresh_bank(self):
        path = self.root / "bank" / bankstore.DB_NAME
        if path.exists():
            path.unlink()

    def rows(self, sql, args=()):
        st = bankstore.Store(self.root / "bank", name=bankstore.DB_NAME)
        try:
            return st.db.execute(sql, args).fetchall()
        finally:
            st.close()

    def statement(self, writer, suffix):
        path = self.root / f"statement.{suffix}"
        return writer(path)


class Formats(FileCase):
    def test_csv_ofx_and_qfx_import_the_same_statement(self):
        cases = (("csv", fixture.write_csv, {"mapping": CSV_MAP, "fmt": "csv"}),
                 ("ofx", fixture.write_ofx, {"fmt": "ofx"}),
                 ("qfx", fixture.write_qfx, {"fmt": "qfx"}))
        previous = None
        for name, writer, kw in cases:
            with self.subTest(fmt=name):
                self.fresh_bank()
                path = self.statement(writer, name)
                src = file_source.FileSource(path=path, account=fixture.IMPORT_ACCOUNT,
                                             institution=fixture.IMPORT_BANK, **kw)
                self.assertEqual(src.sync(self.cfg), {"added": 3, "modified": 0, "removed": 0})
                got = self.rows("SELECT transaction_id, name, amount_cents FROM transactions ORDER BY date")
                self.assertEqual({name: cents for _, name, cents in got}, AMOUNTS)
                if previous is not None:
                    self.assertEqual(got, previous)
                previous = got
                self.assertEqual(self.rows("SELECT COUNT(*) FROM accounts")[0][0], 1)
                item = self.rows("SELECT env, token_item, institution_name FROM items")[0]
                self.assertEqual(item, ("file", "", fixture.IMPORT_BANK))
                self.assertEqual(self.rows("SELECT ok, added FROM sync_runs")[0], (1, 3))
                self.assertEqual(src.sync(self.cfg), {"added": 0, "modified": 0, "removed": 0})

    def test_the_ofx_closing_balance_is_the_account_balance(self):
        src = file_source.FileSource(path=self.statement(fixture.write_ofx, "ofx"), fmt="ofx")
        src.sync(self.cfg)
        self.assertEqual(self.rows("SELECT current_cents, currency FROM balances")[0], (120000, "USD"))

    def test_identical_rows_in_one_file_keep_distinct_ids(self):
        path = self.root / "twins.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n2030-06-02,Bean Cafe,-4.25\n")
        src = file_source.FileSource(path=path, account="checking", mapping={"date": "Date", "amount": "Amount",
                                                        "description": "Description"})
        self.assertEqual(src.sync(self.cfg)["added"], 2)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 2)
        self.assertEqual(src.sync(self.cfg)["added"], 0)


class Amounts(FileCase):
    def test_a_non_finite_amount_is_refused(self):
        for raw in ("NaN", "nan", "inf", "-inf", "Infinity", "1e400"):
            with self.subTest(raw=raw):
                self.assertIsNone(file_source.parse_amount(raw))

    def test_an_amount_with_an_exponent_is_refused(self):
        for raw in ("1e5", "1E5", "2e3", "-1e5", "$1e5", "1.5e3"):
            with self.subTest(raw=raw):
                self.assertIsNone(file_source.parse_amount(raw))

    def test_an_amount_past_the_sixty_four_bit_cent_bound_is_refused(self):
        self.assertIsNone(file_source.parse_amount("1e18"))
        self.assertIsNone(file_source.parse_amount("100000000000000000"))
        self.assertIsNone(file_source.parse_amount("-1e18"))
        path = self.root / "huge.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,1e18\n")
        src = file_source.FileSource(path=path, mapping={"date": "Date", "amount": "Amount",
                                                        "description": "Description"})
        with self.assertRaises(file_source.SourceError):
            src.sync(self.cfg)

    def test_a_two_digit_year_read_as_four_digits_is_refused(self):
        def read(fmt):
            return file_source.parse_csv("Date,Name,Amount\n06/01/26,Shop,-1\n", {"date": "Date", "description": "Name",
                                         "amount": "Amount", "date_format": fmt}, "Daily", "USD", None)
        with self.assertRaisesRegex(file_source.SourceError, "no usable date"):
            read("%m/%d/%Y")
        self.assertEqual(str(read("%m/%d/%y")["transactions"][0]["date"]), "2026-06-01")

    def test_a_comma_group_that_is_not_three_digits_is_refused(self):
        for raw in ("12,5", "1,23", "1,2345", "1,23,456", ",123", "1,,234"):
            with self.subTest(raw=raw):
                self.assertIsNone(file_source.parse_amount(raw))

    def test_a_dot_before_a_comma_is_refused(self):
        for raw in ("1.234,56", "12.5,00", "1.2,345"):
            with self.subTest(raw=raw):
                self.assertIsNone(file_source.parse_amount(raw))

    def test_a_three_digit_comma_group_is_read(self):
        cases = {"1,234.56": 123456, "1,234": 123400, "-1,234.56": -123456,
                 "12,345,678.90": 1234567890, "$1,234.56": 123456}
        for raw, cents in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(file_source.parse_amount(raw), cents)

    def test_the_comma_decimal_option_applies_the_mirror_rule(self):
        self.assertEqual(file_source.parse_amount("1.234,56", ","), 123456)
        self.assertEqual(file_source.parse_amount("12,5", ","), 1250)
        self.assertIsNone(file_source.parse_amount("1,234.56", ","))
        self.assertIsNone(file_source.parse_amount("12.5,00", ","))

    def test_an_amount_in_brackets_is_stored_as_money_out(self):
        path = self.root / "brackets.csv"
        path.write_text('Date,Description,Amount\n2030-06-01,Payroll,"1,500.00"\n2030-06-02,Bean Cafe,(4.25)\n')
        file_source.FileSource(path=path, account="checking", mapping={"date": "Date", "amount": "Amount", "description": "Description"}).sync(self.cfg)
        self.assertEqual(self.rows("SELECT name, amount_cents FROM transactions ORDER BY date"), [("Payroll", -150000), ("Bean Cafe", 425)])

    def test_a_non_finite_amount_in_a_csv_row_refuses_the_file(self):
        path = self.root / "nan.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,NaN\n")
        src = file_source.FileSource(path=path, mapping={"date": "Date", "amount": "Amount",
                                                        "description": "Description"})
        with self.assertRaises(file_source.SourceError) as cm:
            src.sync(self.cfg)
        self.assertIn("row 2", str(cm.exception))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)


class Guards(FileCase):
    def test_a_missing_column_is_named_and_nothing_is_stored(self):
        path = self.statement(fixture.write_csv, "csv")
        with self.assertRaises(file_source.SourceError) as cm:
            file_source.FileSource(path=path, mapping={"date": "Date"}).sync(self.cfg)
        self.assertIn("amount", str(cm.exception))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM items")[0][0], 0)

    def test_a_bad_row_refuses_the_whole_file(self):
        path = self.root / "bad.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n2030-06-03,Broken,nope\n")
        with self.assertRaises(file_source.SourceError) as cm:
            file_source.FileSource(path=path, mapping=CSV_MAP).sync(self.cfg)
        self.assertIn("row 3", str(cm.exception))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_two_accounts_in_one_statement_are_refused(self):
        text = fixture._ofx().replace("</STMTRS>", "</STMTRS><STMTRS><BANKACCTFROM><ACCTID>acc_two</ACCTID>"
                                                    "</BANKACCTFROM></STMTRS>", 1)
        path = self.root / "two.ofx"
        path.write_text(text)
        with self.assertRaises(file_source.SourceError) as cm:
            file_source.FileSource(path=path, fmt="ofx").sync(self.cfg)
        self.assertIn("one account", str(cm.exception))

    def test_an_impossible_posted_date_is_refused(self):
        text = fixture._ofx().replace("<DTPOSTED>20300602", "<DTPOSTED>20260230")
        path = self.root / "bad-day.ofx"
        path.write_text(text)
        with self.assertRaises(file_source.SourceError) as cm:
            file_source.FileSource(path=path, fmt="ofx").sync(self.cfg)
        self.assertIn("transaction 1", str(cm.exception))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_a_transfer_account_inside_a_transaction_does_not_refuse_the_file(self):
        text = fixture._ofx().replace("<STMTTRN>", "<STMTTRN><BANKACCTTO><ACCTID>acc_counter</ACCTID></BANKACCTTO>", 1)
        path = self.root / "transfer.ofx"
        path.write_text(text)
        src = file_source.FileSource(path=path, fmt="ofx")
        self.assertEqual(src.sync(self.cfg)["added"], 3)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 3)

    def test_a_comma_decimal_amount_is_refused_without_the_map_option(self):
        path = self.root / "comma.csv"
        path.write_text('Date,Description,Amount\n2030-06-02,Bean Cafe,"12,50"\n')
        src = file_source.FileSource(path=path, mapping={"date": "Date", "amount": "Amount",
                                                        "description": "Description"})
        with self.assertRaises(file_source.SourceError) as cm:
            src.sync(self.cfg)
        self.assertIn("row 2", str(cm.exception))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_the_decimal_map_option_reads_comma_amounts(self):
        path = self.root / "comma.csv"
        path.write_text('Date,Description,Amount\n2030-06-02,Bean Cafe,"12,50"\n'
                        '2030-06-03,Corner Shop,"1.234,56"\n')
        mapping = {"date": "Date", "amount": "Amount", "description": "Description", "decimal": ","}
        src = file_source.FileSource(path=path, mapping=mapping, account="checking")
        self.assertEqual(src.sync(self.cfg)["added"], 2)
        got = {r[0]: r[1] for r in self.rows("SELECT name, amount_cents FROM transactions")}
        self.assertEqual(got, {"Bean Cafe": -1250, "Corner Shop": -123456})

    def test_an_ofx_with_charset_1252_is_decoded_as_cp1252(self):
        text = fixture._ofx().replace("OFXHEADER:100\n", "OFXHEADER:100\nCHARSET:1252\n")
        path = self.root / "cp1252.ofx"
        path.write_bytes(text.encode("cp1252").replace(b"Bean Cafe", b"Bean Caf\xe9"))
        src = file_source.FileSource(path=path, fmt="ofx")
        self.assertEqual(src.sync(self.cfg)["added"], 3)
        got = {r[0] for r in self.rows("SELECT name FROM transactions")}
        self.assertIn("Bean Caf\xe9", got)

    def test_a_cp1252_statement_without_a_charset_header_falls_back_to_cp1252(self):
        text = fixture._ofx()
        path = self.root / "cp1252.ofx"
        path.write_bytes(text.encode("cp1252").replace(b"Bean Cafe", b"Bean Caf\xe9"))
        src = file_source.FileSource(path=path, fmt="ofx")
        self.assertEqual(src.sync(self.cfg)["added"], 3)
        got = {r[0] for r in self.rows("SELECT name FROM transactions")}
        self.assertIn("Bean Caf\xe9", got)

    def test_a_directory_is_refused_as_not_a_regular_file(self):
        path = self.root / "statements"
        path.mkdir()
        with self.assertRaises(file_source.SourceError) as cm:
            file_source.FileSource(path=path, fmt="csv").sync(self.cfg)
        self.assertIn("not a regular file", str(cm.exception))

    def test_a_fifo_is_refused_at_once(self):
        path = self.root / "pipe.csv"
        try:
            os.mkfifo(path)
        except OSError:
            self.skipTest("this sandbox refuses fifos")
        result = []

        def read():
            try:
                file_source.read_statement(path)
            except Exception as e:
                result.append(e)

        worker = threading.Thread(target=read, daemon=True)
        worker.start()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], file_source.SourceError)
        self.assertIn("not a regular file", str(result[0]))

    def test_a_symlinked_statement_is_refused(self):
        real = self.root / "real.csv"
        real.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
        link = self.root / "link.csv"
        try:
            os.symlink(real, link)
        except OSError:
            self.skipTest("this sandbox refuses symlinks")
        src = file_source.FileSource(path=link, mapping={"date": "Date", "amount": "Amount",
                                                        "description": "Description"})
        with self.assertRaises(file_source.SourceError) as cm:
            src.sync(self.cfg)
        self.assertIn("symlink", str(cm.exception))

    def test_a_statement_over_the_size_cap_is_refused(self):
        path = self.root / "big.csv"
        with open(path, "wb") as fh:
            fh.truncate(file_source.MAX_BYTES + 1)
        src = file_source.FileSource(path=path, mapping={"date": "Date", "amount": "Amount",
                                                        "description": "Description"})
        with self.assertRaises(file_source.SourceError) as cm:
            src.sync(self.cfg)
        self.assertIn("larger than 8 MB", str(cm.exception))

    def test_an_explicit_name_wins_over_the_ofx_org(self):
        path = self.root / "named.ofx"
        path.write_text(fixture._ofx())
        src = file_source.FileSource(path=path, fmt="ofx", institution="Named Bank")
        src.sync(self.cfg)
        self.assertEqual(self.rows("SELECT institution_name FROM items")[0][0], "Named Bank")

    def test_the_import_name_environment_wins_over_the_ofx_org(self):
        path = self.root / "named.ofx"
        path.write_text(fixture._ofx())
        os.environ[file_source.INSTITUTION_NAME] = "Env Bank"
        src = file_source.FileSource(path=path, fmt="ofx")
        src.sync(self.cfg)
        self.assertEqual(self.rows("SELECT institution_name FROM items")[0][0], "Env Bank")

    def test_the_ofx_org_names_the_bank_when_no_name_is_given(self):
        path = self.root / "org.ofx"
        path.write_text(fixture._ofx())
        src = file_source.FileSource(path=path, fmt="ofx")
        src.sync(self.cfg)
        self.assertEqual(self.rows("SELECT institution_name FROM items")[0][0], fixture.IMPORT_BANK)

    def test_a_missing_file_is_a_config_error_not_a_crash(self):
        with self.assertRaises(sources.SourceNotConfigured):
            file_source.FileSource(path=self.root / "gone.csv").sync(self.cfg)
        with self.assertRaises(sources.SourceNotConfigured):
            sources.get("file").sync(self.cfg)


class Environment(FileCase):
    def test_the_environment_configures_the_file_source(self):
        path = self.statement(fixture.write_csv, "csv")
        os.environ.update({file_source.FILE_NAME: str(path), file_source.FORMAT_NAME: "csv",
                           file_source.MAP_NAME: json.dumps(CSV_MAP), file_source.ACCOUNT_NAME: fixture.IMPORT_ACCOUNT,
                           file_source.INSTITUTION_NAME: fixture.IMPORT_BANK})
        self.assertEqual(sources.get("file").sync(self.cfg)["added"], 3)

    def test_the_import_file_command_imports_a_statement(self):
        path = self.statement(fixture.write_ofx, "ofx")
        out = io.StringIO()
        env = {file_source.FILE_NAME: "", "MONEYHUB_DATA_DIR": str(self.cfg.data_dir),
               "MONEYHUB_BANK_DB": str(self.cfg.bank_db)}
        with mock.patch.dict(os.environ, env), mock.patch("moneyhub_oss.config.check_private_dir"), \
                contextlib.redirect_stdout(out):
            code = cli.main(["import-file", str(path), "--format", "ofx", "--name", fixture.IMPORT_BANK])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn('"added": 3', out.getvalue())
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 3)


if __name__ == "__main__":
    unittest.main()
