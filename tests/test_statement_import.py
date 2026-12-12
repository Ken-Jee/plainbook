"""Regression tests for bank files. All statements here are synthetic."""
import sqlite3
from contextlib import closing

from moneyhub_oss.source import MoneySource
from moneyhub_oss.sources import file_source, store
from tests import test_sources_file


def statement(bank="One", amount="1", date="20260101", balance="50", extra=""):
    return (f"<OFX><ORG>{bank}<STMTRS><CURDEF>USD<BANKACCTFROM><ACCTID>A</BANKACCTFROM>"
            f"<STMTTRN><DTPOSTED>20240101<TRNAMT>-{amount}<FITID>X</STMTTRN>{extra}"
            f"<LEDGERBAL><BALAMT>{balance}<DTASOF>{date}</LEDGERBAL></STMTRS></OFX>")


class StatementImport(test_sources_file.FileCase):
    def load(self, text, suffix="ofx", **options):
        path = self.root / f"statement.{suffix}"
        path.write_text(text)
        return file_source.FileSource(path=path, **options).sync(self.cfg)

    def test_missing_currency_requires_an_explicit_code(self):
        text = statement().replace("<CURDEF>USD", "")
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            self.load(text)
        self.assertEqual(self.load(text, currency="USD")["added"], 1)

    def test_separate_banks_and_repeat_imports(self):
        for added in (1, 0):
            for bank, amount in (("One", "1"), ("Two", "9")):
                self.assertEqual(self.load(statement(bank, amount))["added"], added)
        self.assertEqual(self.rows("SELECT institution_name, amount_cents FROM transactions "
                                   "JOIN accounts USING(account_id,item_id) JOIN items USING(item_id) "
                                   "ORDER BY institution_name"), [("One", 100), ("Two", 900)])

    def test_full_reference_and_repeat_suffix_are_distinct(self):
        rows = ["X", "X", "X:2", "Y" * 250 + "1", "Y" * 250 + "2"]
        csv = "Date,Description,Amount,Reference\n" + "".join(f"2026-01-01,Shop,-1,{r}\n" for r in rows)
        for added in (5, 0):
            got = self.load(csv, "csv", mapping=test_sources_file.CSV_MAP, account="A")
            self.assertEqual(got["added"], added)
            self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions"), [(5,)])

    def test_mixed_owners_require_review_before_any_write(self):
        self.load(statement())
        self.rows("UPDATE transactions SET item_id='other'")
        with self.assertRaisesRegex(file_source.SourceError, "original statements"):
            self.load(statement(amount="7", balance="77"))
        self.assertEqual(self.rows("SELECT item_id,amount_cents FROM transactions"), [("other", 100)])
        self.assertEqual(self.rows("SELECT current_cents FROM balances"), [(5000,)])

    def test_rollback_on_transaction_failure(self):
        self.rows("CREATE TRIGGER refuse BEFORE INSERT ON transactions BEGIN SELECT RAISE(ABORT,'stop'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.load(statement())
        for table in ("items", "accounts", "balances", "transactions"):
            self.assertEqual(self.rows(f"SELECT count(*) FROM {table}"), [(0,)], table)

    def test_only_one_source_even_for_card_or_mixed_statements(self):
        card = ("<CCSTMTRS><CURDEF>USD<CCACCTFROM><ACCTID>C</CCACCTFROM><STMTTRN><DTPOSTED>20260101<TRNAMT>-1"
                "<FITID>Y<CCACCTTO><ACCTID>T</CCACCTTO></STMTTRN></CCSTMTRS>")
        for suffix in ("ofx", "qfx"):
            for second in (card, card.replace(">C<", ">D<"), "<CCSTMTRS></CCSTMTRS>",
                           card.replace("CCSTMTRS", "STMTRS").replace("CCACCTFROM", "BANKACCTFROM")):
                with self.assertRaisesRegex(file_source.SourceError, "one account"):
                    self.load(f"<OFX>{card}{second}</OFX>", suffix)
            self.assertEqual(self.rows("SELECT count(*) FROM items"), [(0,)])
            self.assertEqual(self.load(f"<OFX>{card}</OFX>", suffix)["added"], 1)
            self.fresh_bank()

    def test_old_bank_replay_keeps_existing_links_and_recovers_the_date(self):
        item = file_source.item_id_for("One", "A")
        self.cfg.bank_db.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(self.cfg.bank_db)) as db, db:
            db.executescript(store.SCHEMA)
            db.execute("INSERT INTO items(item_id,env,token_item,institution_name) VALUES(?,'file','','One')", (item,))
            db.execute("INSERT INTO accounts(account_id,item_id,name,updated_at) VALUES('A',?,'One','old')", (item,))
            db.execute("INSERT INTO balances VALUES('A','2026-11-01',5000,NULL,NULL,'USD')")
            db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,pending,updated_at) "
                       "VALUES('A:X','A',?,'2024-01-01',100,'USD',0,'old')", (item,))
        with closing(MoneySource(self.cfg.bank_db)) as money:
            self.assertEqual(money.accounts()[0]["current_cents"], 5000)
        self.assertEqual(self.load(statement())["added"], 0)
        self.load(statement("Two", "9").replace("CURDEF>USD", "CURDEF>EUR"))
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            self.load(statement("Two", "9"))
        self.assertEqual(self.rows("SELECT DISTINCT currency FROM balances ORDER BY currency"), [("EUR",), ("USD",)])
        self.assertEqual(self.rows("SELECT account_id,transaction_id FROM transactions WHERE item_id=?", (item,)),
                         [("A", "A:X")])
        self.assertEqual(self.rows("SELECT observed_at FROM balances WHERE account_id='A' ORDER BY observed_at"),
                         [(None,), ("2026-01-01",)])

    def test_backfill_csv_undated_and_newer_zero(self):
        def current():
            with closing(MoneySource(self.cfg.bank_db)) as money:
                return money.accounts()[0]["current_cents"]

        for files in ((statement(), statement(date="20240101", balance="200")),
                      (statement(date="20240101", balance="200"), statement())):
            self.fresh_bank()
            for text in files:
                self.load(text)
            self.assertEqual(current(), 5000)
            self.load(statement(date="", balance="100"))
            self.assertEqual(current(), 5000)
            self.load("Date,Description,Amount\n2024-01-02,Shop,-3\n", "csv",
                      account="A", institution="One", mapping=test_sources_file.CSV_MAP)
            self.assertEqual(current(), 5000)
            self.load(statement(date="20260201", balance="0"))
            self.assertEqual(current(), 0)
            self.assertEqual(self.rows("SELECT count(*) FROM balances WHERE observed_at IS NOT NULL"), [(3,)])
