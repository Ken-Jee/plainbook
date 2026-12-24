"""Regression tests for bank files. All statements here are synthetic."""
import sqlite3
from contextlib import closing
from pathlib import Path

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

    def test_nicknames_ignore_spacing_but_bank_ids_remain_exact(self):
        csv = "Date,Description,Amount,Reference\n2026-01-01,Shop,-1,X\n"
        for label, added in (("Daily  wallet", 1), ("daily Wallet", 0)):
            got = self.load(csv, "csv", account=label, institution="Bank", mapping=test_sources_file.CSV_MAP)
            self.assertEqual(got["added"], added)
        for code in ("X", "x"):
            self.assertEqual(self.load(statement().replace("ACCTID>A", "ACCTID>" + code))["added"], 1)

    def test_only_the_last_four_digits_of_the_account_number_are_kept(self):
        for code, last4 in (("9900110420", "0420"), ("9900-1104-0421", "0421"), ("CHK12", None), ("9900110420S1", None)):
            self.load(statement(bank=f"Bank {code}").replace("ACCTID>A", "ACCTID>" + code))
            self.assertEqual(self.rows(f"SELECT mask FROM accounts JOIN items USING(item_id) WHERE institution_name='Bank {code}'"), [(last4,)], code)
        self.assertEqual(self.rows("SELECT 1 FROM accounts WHERE account_id || name LIKE '%99001%' AND name NOT LIKE 'Bank %'"), [])
        self.load("Date,Description,Amount,Reference\n2026-01-01,Shop,-1,X\n", "csv", account="Wallet 12345", mapping=test_sources_file.CSV_MAP)
        self.assertEqual(self.rows("SELECT mask FROM accounts WHERE name='Wallet 12345'"), [(None,)])

    def test_ambiguous_existing_names_are_not_merged(self):
        with closing(store.Store(self.cfg.bank_db.parent)) as st:
            for name in ("Daily", "DAILY"):
                item = file_source.item_id_for("Imported statement", name)
                st.upsert_item(item, "file", "", None, "Imported statement", None, "old", None)
                st.db.execute("INSERT INTO accounts(account_id,item_id,name,updated_at) VALUES(?,?,?,'old')",
                              (name, item, name))
        def add(name):
            return self.load("Date,Description,Amount\n2026-01-01,Shop,-1\n", "csv",
                             mapping=test_sources_file.CSV_MAP, account=name)

        with self.assertRaisesRegex(file_source.SourceError, "more than one account.*exactly: “DAILY”, “Daily”"):
            add("daily")
        self.assertEqual(self.rows("SELECT count(*) FROM transactions"), [(0,)])
        # The exact spelling is a way forward and touches only its own account.
        for name in ("Daily", "DAILY"):
            self.assertEqual(add(name)["added"], 1)
            self.assertEqual(self.rows("SELECT count(*) FROM transactions WHERE account_id=?", (name,)), [(1,)])

    def test_mixed_owners_require_review_before_any_write(self):
        self.load(statement())
        self.rows("UPDATE transactions SET item_id='other'")
        with self.assertRaisesRegex(file_source.SourceError, "backup.*original statements"):
            self.load(statement(amount="7", balance="77"))
        self.assertEqual(self.rows("SELECT item_id,amount_cents FROM transactions"), [("other", 100)])
        self.assertEqual(self.rows("SELECT current_cents FROM balances"), [(5000,)])

    def test_old_conflicts_explain_how_to_recover(self):
        self.cfg.bank_db.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(self.cfg.bank_db)) as db, db:
            db.executescript(store.SCHEMA)
            db.executescript((Path(__file__).parent / "data/file-cf374a3.sql").read_text())
            db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,pending,updated_at) "
                       "SELECT 'A:X:2',account_id,item_id,date,amount_cents,currency,pending,updated_at FROM transactions")
        repeat = "<STMTTRN><DTPOSTED>20240101<TRNAMT>-2<FITID>X</STMTTRN>"
        with self.assertRaisesRegex(file_source.SourceError, "reference.*export"):
            self.load(statement(extra=repeat))
        self.rows("UPDATE transactions SET currency='EUR'")
        with self.assertRaisesRegex(file_source.SourceError, "currencies.*backup"):
            self.load(statement())
        self.assertEqual(self.rows("SELECT COUNT(*) FROM balances"), [(1,)])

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
            investment = card.replace("CCSTMTRS", "INVSTMTRS").replace("CCACCT", "INVACCT")
            for second in (investment, "<INVSTMTRS>", "<INVACCTFROM>"):
                with self.assertRaisesRegex(file_source.SourceError, "one account"):
                    self.load(f"<OFX>{investment}{second.replace('>C<', '>D<')}</OFX>", suffix)
            for second in (card, card.replace(">C<", ">D<"), "<CCSTMTRS></CCSTMTRS>",
                           card.replace("CCSTMTRS", "STMTRS").replace("CCACCTFROM", "BANKACCTFROM")):
                with self.assertRaisesRegex(file_source.SourceError, "one account"):
                    self.load(f"<OFX>{card}{second}</OFX>", suffix)
            self.assertEqual(self.rows("SELECT count(*) FROM items"), [(0,)])
            self.assertEqual(self.load(f"<OFX>{card}</OFX>", suffix)["added"], 1)
            self.fresh_bank()

    def test_legacy_balance_uses_import_day_and_keeps_links(self):
        item = file_source.item_id_for("One", "A")
        self.cfg.bank_db.parent.mkdir(mode=0o700)
        with closing(sqlite3.connect(self.cfg.bank_db)) as db, db:
            db.executescript(store.SCHEMA)
            db.executescript((Path(__file__).parent / "data/file-cf374a3.sql").read_text())
        with closing(MoneySource(self.cfg.bank_db)) as money:
            self.assertEqual(money.accounts()[0]["current_cents"], 5000)
        self.assertEqual(self.load(statement(date="20240101", balance="200"))["added"], 0)
        with closing(MoneySource(self.cfg.bank_db)) as money:
            self.assertEqual(money.accounts()[0]["current_cents"], 5000)
        self.load(statement("Two", "9").replace("CURDEF>USD", "CURDEF>EUR"))
        with self.assertRaisesRegex(file_source.SourceError, "currency"):
            self.load(statement("Two", "9"))
        self.assertEqual(self.rows("SELECT DISTINCT currency FROM balances ORDER BY currency"), [("EUR",), ("USD",)])
        self.assertEqual(self.rows("SELECT account_id,transaction_id FROM transactions WHERE item_id=?", (item,)),
                         [("A", "A:X")])
        self.assertEqual(self.rows("SELECT observed_at FROM balances WHERE account_id='A' ORDER BY observed_at"),
                         [("2024-01-01",), ("2026-11-01",)])
        self.load(statement(date="20261102", balance="0"))
        with closing(MoneySource(self.cfg.bank_db)) as money:
            self.assertEqual(money.accounts()[0]["current_cents"], 0)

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
