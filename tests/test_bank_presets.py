from __future__ import annotations

import contextlib
import csv
import io
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from moneyhub_oss import cli
from moneyhub_oss.config import Config
from moneyhub_oss.intake import parsers
from moneyhub_oss.sources import file_source, presets, store as bankstore

BANKS = Path(__file__).resolve().parent / "data" / "banks"

FIXTURES = {
    "card-three-column": "card-positive",
    "card-clearing-date": "card-clearing-date",
    "bank-three-column": "signed-amount",
    "card-debit-credit": "debit-credit",
    "bank-posting-date": "signed-amount",
    "card-debit-credit-status": "debit-credit",
    "bank-withdrawal-deposit": "quoted-withdrawal-deposit",
    "card-trans-date": "card-positive",
    "ofx-qfx": None,
    "bank-iso-date": "iso-date-signed",
    "bank-no-header": "positional-no-header",
}

MAIN = {
    "card-three-column": "statement.csv",
    "card-clearing-date": "statement.csv",
    "bank-three-column": "statement.csv",
    "card-debit-credit": "statement.csv",
    "bank-posting-date": "statement.csv",
    "card-debit-credit-status": "statement.csv",
    "bank-withdrawal-deposit": "statement.csv",
    "card-trans-date": "statement.csv",
    "ofx-qfx": "statement.ofx",
    "bank-iso-date": "statement.csv",
    "bank-no-header": "statement.csv",
}


def lines_of(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8", errors="replace").splitlines()


def scratch_csv(case: unittest.TestCase, text: str) -> Path:
    directory = tempfile.TemporaryDirectory()
    case.addCleanup(directory.cleanup)
    path = Path(directory.name) / "statement.csv"
    path.write_text(text, encoding="utf-8")
    return path


SPECS = {
    "card-three-column": {"date": "Date", "description": "Description", "amount": "Amount", "sign": "card"},
    "card-clearing-date": {"date": "Transaction Date", "description": "Description", "amount": "Amount (USD)",
                  "sign": "card", "extra": ("Merchant", "Category", "Type", "Purchased By")},
    "bank-three-column": {"date": "Date", "description": "Description", "amount": "Amount", "sign": "bank"},
    "card-debit-credit": {"date": "Transaction Date", "description": "Description", "debit": "Debit",
                   "credit": "Credit"},
    "bank-posting-date": {"date": "Posting Date", "description": "Description", "amount": "Amount", "sign": "bank"},
    "card-debit-credit-status": {"date": "Date", "description": "Description", "debit": "Debit", "credit": "Credit",
             "pending": "Status"},
    "bank-withdrawal-deposit": {"date": "Posting Date", "description": "Description", "debit": "Withdrawal",
                    "credit": "Deposit"},
    "card-trans-date": {"date": "Trans. Date", "description": "Description", "amount": "Amount", "sign": "card"},
    "ofx-qfx": {"ofx": True},
    "bank-iso-date": {"date": "Date", "description": "Description", "amount": "Amount", "sign": "bank",
             "date_format": "%Y-%m-%d"},
    "bank-no-header": {"positional": ["date", "amount", None, None, "description"]},
}


def cents(raw) -> int:
    text = str(raw or "").strip().replace("$", "")
    negative = text.startswith("(") and text.endswith(")")
    value = float(text.strip("()").replace(",", "") or 0)
    return int(round((-value if negative else value) * 100))


def expected(dirname: str) -> tuple[int, int]:
    spec = SPECS[dirname]
    path = BANKS / dirname / MAIN[dirname]
    total, count = 0, 0
    if spec.get("ofx"):
        for block in re.split(r"<STMTTRN>", path.read_text(encoding="utf-8"))[1:]:
            body = block.split("</STMTTRN>")[0]
            total += -cents(re.search(r"<TRNAMT>([^<\r\n>]*)", body).group(1))
            count += 1
        return count, total
    if spec.get("positional"):
        for row in csv.reader(lines_of(path)):
            if not any(cell.strip() for cell in row):
                continue
            total += -cents(row[1])
            count += 1
        return count, total
    for row in csv.DictReader(lines_of(path)):
        if spec.get("pending") and row[spec["pending"]].strip().lower().startswith("pending"):
            continue
        if "amount" in spec:
            total += cents(row[spec["amount"]]) * (-1 if spec["sign"] == "bank" else 1)
        else:
            total += cents(row[spec["debit"]]) - cents(row[spec["credit"]])
        count += 1
    return count, total


def stored(text: str, mapping: dict) -> tuple[int, int]:
    got = file_source.parse_csv(text, mapping, "acc_synthetic", "USD", None)
    rows = got["transactions"]
    return len(rows), sum(row["amount_cents"] for row in rows)


def raw_mapping(dirname: str) -> dict:
    spec = SPECS[dirname]
    date_format = spec.get("date_format", "%m/%d/%Y")
    if spec.get("positional"):
        return {"positional": list(spec["positional"]), "date": "date", "amount": "amount",
                "description": "description", "date_format": date_format}
    mapping = {"date": spec["date"], "description": spec["description"], "date_format": date_format,
               "outflow": "positive" if spec.get("sign") == "card" else "negative"}
    if "amount" in spec:
        mapping["amount"] = spec["amount"]
    else:
        mapping["debit"], mapping["credit"] = spec["debit"], spec["credit"]
    if spec.get("pending"):
        mapping["pending"] = spec["pending"]
    return mapping


class SplitAndPositional(unittest.TestCase):
    def test_two_split_columns_become_one_signed_amount(self):
        for dirname in ("card-debit-credit", "card-debit-credit-status"):
            with self.subTest(layout=dirname):
                text = (BANKS / dirname / MAIN[dirname]).read_text(encoding="utf-8")
                self.assertEqual(stored(text, raw_mapping(dirname)), expected(dirname))

    def test_a_fully_quoted_withdrawal_and_deposit_file_reads(self):
        text = (BANKS / "bank-withdrawal-deposit" / MAIN["bank-withdrawal-deposit"]).read_text(encoding="utf-8")
        self.assertIn('"Harbor Electric Co"', text)
        self.assertEqual(stored(text, raw_mapping("bank-withdrawal-deposit")), expected("bank-withdrawal-deposit"))

    def test_a_headerless_file_reads_by_column_position(self):
        text = (BANKS / "bank-no-header" / MAIN["bank-no-header"]).read_text(encoding="utf-8")
        self.assertEqual(stored(text, raw_mapping("bank-no-header")), expected("bank-no-header"))

    def test_a_pending_status_row_is_left_out(self):
        text = ("Status,Date,Description,Debit,Credit\n"
                "Pending,09/01/2026,Northwind Grocery,10.00,\n"
                "Cleared,09/02/2026,Contoso Coffee,12.50,\n")
        mapping = {"date": "Date", "description": "Description", "debit": "Debit", "credit": "Credit",
                   "pending": "Status", "date_format": "%m/%d/%Y"}
        self.assertEqual(stored(text, mapping), (1, 1250))

    def test_a_missing_split_side_reads_as_zero(self):
        text = "Date,Description,Debit,Credit\n09/01/2026,Northwind Traders Payroll,,2450.00\n"
        mapping = {"date": "Date", "description": "Description", "debit": "Debit", "credit": "Credit",
                   "date_format": "%m/%d/%Y"}
        self.assertEqual(stored(text, mapping), (1, -245000))

    def test_a_signed_split_cell_keeps_the_direction_of_its_column(self):
        text = ("Date,Description,Debit,Credit\n"
                "09/01/2026,Northwind Grocery,-4.50,\n"
                "09/02/2026,City Water,12.00,\n"
                "09/03/2026,Contoso Refund,,-7.00\n")
        mapping = {"date": "Date", "description": "Description", "debit": "Debit", "credit": "Credit",
                   "date_format": "%m/%d/%Y"}
        got = file_source.parse_csv(text, mapping, "acc_synthetic", "USD", None)
        self.assertEqual([t["amount_cents"] for t in got["transactions"]], [450, 1200, -700])

    def test_a_split_file_with_no_amount_column_is_named(self):
        text = (BANKS / "card-debit-credit" / MAIN["card-debit-credit"]).read_text(encoding="utf-8")
        with self.assertRaises(file_source.SourceError) as cm:
            stored(text, {"date": "Transaction Date", "description": "Description", "amount": "Amount"})
        self.assertIn("Amount", str(cm.exception))


class FixtureTree(unittest.TestCase):
    def test_every_layout_has_one_main_file_and_an_edge_case_file(self):
        found = sorted(p.name for p in BANKS.iterdir() if p.is_dir())
        self.assertEqual(found, sorted(FIXTURES))
        for name in sorted(FIXTURES):
            with self.subTest(layout=name):
                self.assertTrue((BANKS / name / MAIN[name]).is_file())
                self.assertTrue((BANKS / name / "edge-cases.csv").is_file())

    def test_no_fixture_line_has_a_run_of_thirteen_digits(self):
        bad = []
        for path in sorted(BANKS.rglob("*")):
            if not path.is_file():
                continue
            for n, line in enumerate(lines_of(path), start=1):
                if re.search(r"[0-9]{13,}", line):
                    bad.append(f"{path.relative_to(BANKS)}:{n}")
        self.assertEqual(bad, [])

    def test_the_ofx_fit_ids_are_short_and_alphanumeric(self):
        for name in ("statement.ofx", "statement.qfx"):
            with self.subTest(file=name):
                text = (BANKS / "ofx-qfx" / name).read_text(encoding="utf-8")
                ids = re.findall(r"<FITID>([^<\r\n]*)", text)
                self.assertEqual(len(ids), 39)
                self.assertEqual(len(set(ids)), 39)
                for value in ids:
                    self.assertRegex(value, r"^SYN-A[0-9]{4}$")
                    self.assertLessEqual(len(re.sub(r"\D", "", value)), 4)

    def test_every_ofx_date_is_eight_digits(self):
        for name in ("statement.ofx", "statement.qfx"):
            with self.subTest(file=name):
                text = (BANKS / "ofx-qfx" / name).read_text(encoding="utf-8")
                stamps = re.findall(r"<(?:DTPOSTED|DTSERVER|DTSTART|DTEND|DTASOF)>([^<>\r\n]*)", text)
                self.assertTrue(stamps)
                for value in stamps:
                    self.assertRegex(value, r"^[0-9]{8}$")


class PresetTable(unittest.TestCase):
    def test_the_presets_are_named_by_shape_and_are_unverified(self):
        self.assertEqual(presets.names(), sorted(["signed-amount", "debit-credit", "card-positive",
                                                  "positional-no-header", "quoted-withdrawal-deposit",
                                                  "iso-date-signed", "card-clearing-date"]))
        for name in presets.names():
            with self.subTest(preset=name):
                preset = presets.get(name)
                self.assertIs(preset.verified, False)
                self.assertTrue(preset.layouts or preset.positional)
                self.assertIn(preset.sign, (presets.BANK, presets.CARD))

    def test_every_csv_fixture_shape_names_a_preset(self):
        for dirname, shape in sorted(FIXTURES.items()):
            if shape is None:
                continue
            with self.subTest(layout=dirname):
                self.assertIn(shape, presets.names())

    def test_an_unknown_preset_lists_the_choices(self):
        with self.assertRaises(KeyError) as cm:
            presets.get("examplebank")
        for name in presets.names():
            self.assertIn(name, str(cm.exception))

    def test_an_exact_header_match_finds_the_shape(self):
        for dirname, shape in sorted(FIXTURES.items()):
            if shape is None or shape == "positional-no-header":
                continue
            with self.subTest(layout=dirname):
                heads = file_source.csv_headers((BANKS / dirname / MAIN[dirname]).read_text(encoding="utf-8"))
                found = presets.detect(heads)
                self.assertIsNotNone(found)
                self.assertEqual(found.name, shape)

    def test_a_reordered_or_extended_header_is_not_an_exact_match(self):
        self.assertIsNone(presets.detect(["Date", "Description", "Amount", "Balance"]))
        self.assertIsNone(presets.detect(["Amount", "Date", "Description"]))
        self.assertIsNone(presets.detect(["Date", "Posted Date", "Description", "Amount", "Category"]))
        self.assertIsNone(presets.detect([]))

    def test_the_mapping_carries_the_sign_convention(self):
        self.assertEqual(presets.mapping("signed-amount")["outflow"], "negative")
        self.assertEqual(presets.mapping("iso-date-signed")["outflow"], "negative")
        self.assertEqual(presets.mapping("card-positive")["outflow"], "positive")
        self.assertEqual(presets.mapping("card-clearing-date")["outflow"], "positive")
        self.assertEqual(presets.mapping("iso-date-signed")["date_format"], "%Y-%m-%d")

    def test_a_split_preset_maps_debit_and_credit_columns(self):
        mapping = presets.mapping("debit-credit", ["Status", "Date", "Description", "Debit", "Credit"])
        self.assertEqual((mapping["debit"], mapping["credit"], mapping["pending"]),
                         ("Debit", "Credit", "Status"))
        self.assertNotIn("amount", mapping)
        mapping = presets.mapping("quoted-withdrawal-deposit")
        self.assertEqual((mapping["debit"], mapping["credit"]), ("Withdrawal", "Deposit"))

    def test_a_positional_preset_maps_columns_by_position(self):
        mapping = presets.mapping("positional-no-header")
        self.assertEqual(mapping["positional"], ["date", "amount", None, None, "description"])
        self.assertEqual((mapping["date"], mapping["amount"], mapping["description"]),
                         ("date", "amount", "description"))


class BankCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = Config(bank_db=self.root / "bank" / bankstore.DB_NAME, data_dir=self.root / "data",
                          pin=None, no_auth=True)
        self.env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        self.env.start()
        for name in (file_source.FILE_NAME, file_source.FORMAT_NAME, file_source.MAP_NAME,
                     file_source.PRESET_NAME, file_source.ACCOUNT_NAME, file_source.INSTITUTION_NAME,
                     "MONEYHUB_DATA_DIR", "MONEYHUB_BANK_DB", "MONEYHUB_NO_AUTH", "MONEYHUB_PLUGINS"):
            os.environ.pop(name, None)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def fresh(self):
        path = self.root / "bank" / bankstore.DB_NAME
        if path.exists():
            path.unlink()

    def rows(self, sql, args=()):
        st = bankstore.Store(self.root / "bank", name=bankstore.DB_NAME)
        try:
            return st.db.execute(sql, args).fetchall()
        finally:
            st.close()

    def import_preset(self, dirname: str, preset: str | None = None, path: Path | None = None):
        src = file_source.FileSource(path=path or (BANKS / dirname / MAIN[dirname]),
                                     preset=preset or FIXTURES[dirname], account="acc_synthetic",
                                     institution="Synthetic Bank")
        return src.sync(self.cfg)

    def total(self) -> tuple[int, int]:
        count, summed = self.rows("SELECT COUNT(*), SUM(amount_cents) FROM transactions")[0]
        return count, summed or 0


class PresetImports(BankCase):
    def test_every_main_file_imports_to_the_expected_count_and_net(self):
        for dirname, shape in sorted(FIXTURES.items()):
            if shape is None:
                continue
            with self.subTest(layout=dirname):
                self.fresh()
                counts = self.import_preset(dirname)
                self.assertEqual(counts, {"added": expected(dirname)[0], "modified": 0, "removed": 0})
                self.assertEqual(self.total(), expected(dirname))

    def test_a_card_charge_is_stored_as_spend_not_as_income(self):
        self.assertIn("Harbor Electric Co,96.40", (BANKS / "card-three-column" / MAIN["card-three-column"]).read_text())
        self.assertIn("HARBOR ELECTRIC CO,-96.40", (BANKS / "bank-posting-date" / MAIN["bank-posting-date"]).read_text())
        for dirname in ("card-three-column", "card-trans-date", "card-clearing-date"):
            with self.subTest(layout=dirname):
                self.fresh()
                self.import_preset(dirname)
                got = self.rows("SELECT amount_cents FROM transactions WHERE name='Harbor Electric Co' "
                                "AND date='2026-08-03'")
                self.assertEqual([row[0] for row in got], [9640])
        self.fresh()
        self.import_preset("bank-posting-date")
        got = self.rows("SELECT amount_cents FROM transactions WHERE date='2026-08-03' AND amount_cents=9640")
        self.assertEqual(len(got), 1)

    def test_a_card_payment_is_stored_as_money_in(self):
        self.fresh()
        self.import_preset("card-three-column")
        got = self.rows("SELECT amount_cents FROM transactions WHERE name='Northwind Traders Payroll' "
                        "AND date='2026-08-07'")
        self.assertEqual([row[0] for row in got], [-245000])

    def test_the_canonical_three_column_layout_keeps_the_bank_sign(self):
        path = self.root / "plain.csv"
        path.write_text("Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
        src = file_source.FileSource(path=path, mapping={"date": "Date", "amount": "Amount",
                                                         "description": "Description"}, account="checking")
        self.assertEqual(src.sync(self.cfg), {"added": 1, "modified": 0, "removed": 0})
        self.assertEqual(self.rows("SELECT amount_cents FROM transactions")[0][0], 425)

    def test_the_three_column_header_is_ambiguous_so_it_needs_the_preset(self):
        card_three_column = BANKS / "card-three-column" / MAIN["card-three-column"]
        heads = file_source.csv_headers(card_three_column.read_text(encoding="utf-8"))
        self.assertEqual(presets.detect(heads).name, "card-positive")
        self.assertEqual(parsers.CsvBankParser().detect(card_three_column), 0.92)

    def test_clearing_date_extra_columns_are_ignored(self):
        path = BANKS / "card-clearing-date" / MAIN["card-clearing-date"]
        heads = file_source.csv_headers(path.read_text(encoding="utf-8"))
        for name in SPECS["card-clearing-date"]["extra"]:
            self.assertIn(name, heads)
        self.fresh()
        self.import_preset("card-clearing-date")
        self.assertEqual(self.total(), expected("card-clearing-date"))


class PresetDetection(unittest.TestCase):
    def test_a_header_match_is_six_tenths_and_a_declared_preset_is_nine(self):
        parser = parsers.CsvBankParser()
        for dirname in ("bank-posting-date", "bank-three-column", "card-debit-credit", "card-debit-credit-status", "bank-withdrawal-deposit", "bank-iso-date", "card-trans-date",
                        "card-clearing-date"):
            with self.subTest(layout=dirname):
                self.assertEqual(parser.detect(BANKS / dirname / MAIN[dirname]), presets.PRESET_CONFIDENCE)
        self.assertEqual(presets.PRESET_CONFIDENCE, 0.6)
        self.assertEqual(presets.USER_MAP_CONFIDENCE, 0.9)
        self.assertEqual(parsers.CsvBankParser(preset="signed-amount").detect(BANKS / "bank-posting-date" / MAIN["bank-posting-date"]),
                         presets.USER_MAP_CONFIDENCE)

    def test_an_unknown_layout_stays_below_the_cutoff(self):
        parser = parsers.CsvBankParser()
        self.assertEqual(parser.detect(BANKS / "ofx-qfx" / MAIN["ofx-qfx"]), 0.0)
        self.assertLess(parser.detect(scratch_csv(self, "Who,What\nx,y\n")), 0.5)

    def test_a_detected_preset_is_named_on_the_parse_result(self):
        parser = parsers.CsvBankParser(account="acc_synthetic")
        result = parser.parse(BANKS / "bank-posting-date" / MAIN["bank-posting-date"])
        self.assertEqual(result.preset, "signed-amount")
        self.assertEqual(len(result.rows), expected("bank-posting-date")[0])
        self.assertEqual(sum(row["amount_cents"] for row in result.rows), expected("bank-posting-date")[1])

    def test_the_canonical_layout_is_not_named_as_a_preset(self):
        path = scratch_csv(self, "Date,Description,Amount\n2030-06-02,Bean Cafe,-4.25\n")
        result = parsers.CsvBankParser(account="acc_synthetic").parse(path)
        self.assertIsNone(result.preset)
        self.assertEqual([row["amount_cents"] for row in result.rows], [425])


class OfxParity(unittest.TestCase):
    def test_ofx_and_qfx_give_identical_rows(self):
        registry = parsers.registry_for()
        ofx_path = BANKS / "ofx-qfx" / "statement.ofx"
        qfx_path = BANKS / "ofx-qfx" / "statement.qfx"
        ofx, qfx = registry.best(ofx_path), registry.best(qfx_path)
        self.assertEqual((ofx.name, qfx.name), ("ofx", "qfx"))
        one, two = ofx.parse(ofx_path), qfx.parse(qfx_path)
        self.assertEqual(one.rows, two.rows)
        self.assertEqual(len(one.rows), expected("ofx-qfx")[0])
        self.assertEqual(sum(row["amount_cents"] for row in one.rows), expected("ofx-qfx")[1])


class EdgeCases(BankCase):
    def test_each_edge_case_file_is_refused_rather_than_misread(self):
        for dirname in sorted(FIXTURES):
            with self.subTest(layout=dirname):
                self.fresh()
                with self.assertRaises(file_source.SourceError) as cm:
                    self.import_preset(dirname, preset="card-positive", path=BANKS / dirname / "edge-cases.csv")
                self.assertIn("row 2", str(cm.exception))
                self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_the_well_formed_edge_rows_keep_their_own_meaning(self):
        path = self.root / "edge.csv"
        path.write_text("Date,Description,Amount\n"
                        "09/17/2026,Zero amount,0.00\n"
                        "09/18/2026,Duplicate of the row above,0.00\n"
                        "09/18/2026,Duplicate of the row above,0.00\n"
                        "09/20/2026,Café Déjà Vu,-9.99\n"
                        "09/21/2026,Amount in parentheses,(15.00)\n"
                        "09/22/2026,Trailing spaces in description   ,-3.25   \n", encoding="utf-8")
        src = file_source.FileSource(path=path, preset="card-positive", account="acc_synthetic")
        self.assertEqual(src.sync(self.cfg), {"added": 6, "modified": 0, "removed": 0})
        got = self.rows("SELECT name, amount_cents FROM transactions ORDER BY date, transaction_id")
        self.assertEqual([tuple(row) for row in got],
                         [("Zero amount", 0), ("Duplicate of the row above", 0),
                          ("Duplicate of the row above", 0), ("Café Déjà Vu", -999),
                          ("Amount in parentheses", -1500), ("Trailing spaces in description", -325)])


class CommandLine(BankCase):
    def run_cli(self, argv):
        out = io.StringIO()
        env = {"MONEYHUB_DATA_DIR": str(self.cfg.data_dir), "MONEYHUB_BANK_DB": str(self.cfg.bank_db),
               "MONEYHUB_NO_AUTH": "1"}
        with mock.patch.dict(os.environ, env), mock.patch("moneyhub_oss.config.check_private_dir"), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = cli.main(argv)
        return code, out.getvalue()

    def test_import_file_with_a_preset_names_the_unverified_layout(self):
        self.fresh()
        code, out = self.run_cli(["import-file", str(BANKS / "bank-no-header" / MAIN["bank-no-header"]),
                                  "--preset", "positional-no-header", "--account", "checking"])
        self.assertEqual(code, 0, out)
        self.assertIn("preset=positional-no-header", out)
        self.assertIn(presets.UNVERIFIED_NOTE, out)
        self.assertEqual(self.total(), expected("bank-no-header"))

    def test_import_file_with_an_unknown_preset_stops(self):
        code, out = self.run_cli(["import-file", str(BANKS / "card-three-column" / MAIN["card-three-column"]), "--preset", "examplebank"])
        self.assertEqual(code, 1)
        self.assertIn("unknown preset", out)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM transactions")[0][0], 0)

    def test_a_preset_and_a_map_are_refused_together(self):
        code, out = self.run_cli(["import-file", str(BANKS / "card-three-column" / MAIN["card-three-column"]), "--preset",
                                  "card-positive", "--map", '{"date": "Date", "amount": "Amount"}'])
        self.assertEqual(code, 1)
        self.assertIn("not both", out)

    def test_intake_with_a_preset_names_the_unverified_layout(self):
        code, out = self.run_cli(["intake", str(BANKS / "card-three-column" / MAIN["card-three-column"]), "--preset", "card-positive",
                                  "--account", "acc_synthetic"])
        self.assertEqual(code, 0, out)
        self.assertIn("preset=card-positive", out)
        self.assertIn(presets.UNVERIFIED_NOTE, out)
        self.assertEqual(self.total(), expected("card-three-column"))

    def test_intake_auto_detects_an_unambiguous_layout(self):
        code, out = self.run_cli(["intake", str(BANKS / "bank-posting-date" / MAIN["bank-posting-date"]),
                                  "--account", "acc_synthetic"])
        self.assertEqual(code, 0, out)
        self.assertIn("preset=signed-amount", out)
        self.assertIn(presets.UNVERIFIED_NOTE, out)
        self.assertEqual(self.total(), expected("bank-posting-date"))


if __name__ == "__main__":
    unittest.main()
