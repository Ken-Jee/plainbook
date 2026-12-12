from __future__ import annotations

import contextlib
import http.client
import sqlite3
import io
import json
import tempfile
import time
import unittest
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from moneyhub_oss.config import Config
from moneyhub_oss.intake import uploads
from tests.test_security import SignedIn

BANKS = Path(__file__).parent / "data" / "banks"
OFX = (BANKS / "ofx-qfx" / "statement.ofx").read_bytes()
NO_HEADER = (BANKS / "bank-no-header" / "statement.csv").read_bytes()
BAD_CSV = b"Item,Colour,Size\nshirt,blue,M\n"


class UploadEndpoint(SignedIn):

    def upload(self, body=OFX, name="statement.ofx", preset=None, headers=None, cookie=True, account=None):
        query = "?" + urlencode({"name": name, **({"preset": preset} if preset else {}),
                                **({"account": account} if account else {})})
        return self.req("POST", uploads.PATH + query, body=body, cookie=cookie,
                        headers={"Content-Type": "application/octet-stream", "Origin": f"http://127.0.0.1:{self.port}",
                                 **(headers or {})})

    def inbox(self):
        d = uploads.inbox(self.cfg.data_dir)
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []

    def test_a_signed_out_or_cross_site_upload_is_refused_and_nothing_is_kept(self):
        before = self.inbox()
        self.assertEqual(self.upload(cookie=False)[0], 401)
        self.assertEqual(self.upload(headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.upload(headers={"Origin": "", "Sec-Fetch-Site": "none"})[0], 403)
        self.assertEqual(self.upload(headers={"Authorization": "Bearer mhr_x"})[0], 401)
        self.assertEqual(self.inbox(), before)

    def test_only_a_csv_ofx_or_qfx_that_looks_like_one_is_taken(self):
        before = self.inbox()
        st, data, _ = self.upload(name="statement.pdf")
        self.assertEqual((st, json.loads(data)["error"]), (415, "send a CSV, OFX or QFX file"))
        st, data, _ = self.upload(body=b"Date,Description,Amount\n", name="statement.ofx")
        self.assertEqual((st, json.loads(data)["error"]), (415, "the file is not the type it says"))
        self.assertEqual(self.upload(body=b"%PDF-1.7\n%stuff", name="statement.csv")[0], 415)
        self.assertEqual(self.upload(preset="no-such-layout", name="statement.csv", body=NO_HEADER)[0], 400)
        self.assertEqual(self.upload(body=b"", name="statement.csv")[0], 400)
        self.assertEqual(self.inbox(), before)

    def test_a_file_over_the_intake_limit_is_refused_before_it_is_read(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("POST", uploads.PATH + "?name=big.ofx")
        for k, v in {"Cookie": self.cookie, "Origin": f"http://127.0.0.1:{self.port}",
                     "Content-Length": str(self.cfg.intake_max_mb * 1024 * 1024 + 1)}.items():
            c.putheader(k, v)
        c.endheaders()
        r = c.getresponse()
        self.assertEqual((r.status, json.loads(r.read())["error"]), (413, f"a bank file can be at most {self.cfg.intake_max_mb} MB"))
        c.close()

    def worker_seen(self, ago_s=0):
        at = datetime.fromtimestamp(time.time() - ago_s, timezone.utc).replace(microsecond=0).isoformat()
        (Path(self.cfg.data_dir) / "schedule.json").write_text(json.dumps({"jobs": {"uploads": {"at": at, "state": "ok"}}}))

    def test_a_good_upload_waits_in_the_inbox_for_the_jobs_worker(self):
        self.worker_seen()
        self.addCleanup((Path(self.cfg.data_dir) / "schedule.json").unlink, missing_ok=True)
        st, data, _ = self.upload(body=NO_HEADER, name="My Bank.csv", preset="positional-no-header", account="Daily")
        self.assertEqual(st, 201, data)
        got = json.loads(data)
        self.assertEqual((got["state"], got["worker"]), ("queued", True))
        d = uploads.inbox(self.cfg.data_dir)
        self.assertEqual((d / f"{got['id']}.upload").read_bytes(), NO_HEADER)
        self.assertEqual(json.loads((d / f"{got['id']}.request.json").read_text()),
                         {"name": "My Bank.csv", "preset": "positional-no-header", "account": "Daily"})
        self.assertEqual(oct(d.stat().st_mode & 0o777), "0o700")
        st, data, _ = self.req("GET", f"{uploads.PATH}?id={got['id']}")
        self.assertEqual((st, json.loads(data)), (200, {"id": got["id"], "state": "queued", "worker": True}))
        self.assertEqual(self.req("GET", f"{uploads.PATH}?id={'0' * 32}")[0], 404)
        self.assertEqual(self.req("GET", f"{uploads.PATH}?id=../x")[0], 404)
        self.assertEqual(self.req("GET", f"{uploads.PATH}?id={got['id']}", cookie=False)[0], 401)

    def test_with_no_jobs_worker_the_app_imports_the_file_itself(self):
        self.worker_seen(ago_s=uploads.WORKER_S + 60)
        self.addCleanup((Path(self.cfg.data_dir) / "schedule.json").unlink, missing_ok=True)
        st, data, _ = self.upload()
        got = json.loads(data)
        self.assertEqual((st, got["state"], got["worker"]), (201, "queued", False))
        deadline = time.time() + 30
        while True:
            body = json.loads(self.req("GET", f"{uploads.PATH}?id={got['id']}")[1])
            if body["state"] == "done" or time.time() > deadline:
                break
            time.sleep(0.2)
        self.assertEqual((body["state"], body["status"]), ("done", "loaded"), body)


class UploadImport(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        (root / "data").mkdir(mode=0o700)
        self.cfg = Config(bank_db=root / "bank.sqlite", data_dir=root / "data", pin=None, no_auth=True)

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, body, name, preset=None, account=None):
        return uploads.receive(io.BytesIO(body), len(body), name, preset, self.cfg.data_dir, account=account)

    def run_job(self, *ids):
        from moneyhub_oss import cli
        job, = cli._sched_jobs(self.cfg, ["uploads"])
        self.assertEqual((job.name, job.every), ("uploads", 5))
        self.assertEqual(job.run(), {"files": len(ids)})
        return [uploads.status(self.cfg.data_dir, i) for i in ids]

    def test_an_ofx_is_imported_once_and_a_second_upload_is_skipped(self):
        first, = self.run_job(self.send(OFX, "statement.ofx"))
        self.assertEqual({k: first[k] for k in ("state", "status", "added", "skipped", "accounts", "transactions", "error")},
                         {"state": "done", "status": "loaded", "added": 39, "skipped": 0, "accounts": 1, "transactions": 39,
                          "error": None})
        again, = self.run_job(self.send(OFX, "statement.ofx"))
        self.assertEqual((again["status"], again["added"], again["error"]), ("duplicate", 0, None))
        self.assertEqual(sorted(p.suffix for p in uploads.inbox(self.cfg.data_dir).iterdir()), [".json", ".json"])

    def test_a_csv_with_an_unknown_layout_lists_the_presets_and_a_retry_with_one_imports_it(self):
        bad, headerless = self.run_job(self.send(BAD_CSV, "export.csv"), self.send(NO_HEADER, "statement.csv"))
        for got in (bad, headerless):
            self.assertEqual(got["status"], "failed")
            self.assertEqual(got["error"], uploads.LAYOUT)
            self.assertIn("positional-no-header", got["presets"])
        wrong, = self.run_job(self.send(NO_HEADER, "statement.csv", "debit-credit"))
        self.assertEqual((wrong["status"], wrong["error"]), ("failed", uploads.WRONG_LAYOUT))
        fixed, = self.run_job(self.send(NO_HEADER, "statement.csv", "positional-no-header", "Daily"))
        self.assertEqual((fixed["status"], fixed["added"], fixed["presets"]), ("loaded", 39, []))

    def test_unlabelled_csvs_need_a_destination(self):
        for n in (1, 9):
            data = f"Date,Description,Amount,Reference\n2026-01-01,Shop,-{n},1\n".encode()
            result, = self.run_job(self.send(data, f"{n}.csv"))
            self.assertEqual(result["status"], "failed", result)
            self.assertIn("account", result["error"])
        with contextlib.closing(sqlite3.connect(self.cfg.bank_db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM transactions").fetchone()[0], 0)

    def test_nickname_variants_keep_both_kinds_of_5d73934_keys(self):
        data = b"Date,Description,Amount,Reference\n2026-01-01,Shop,-3,X\n2026-01-02,Cafe,-4,\n"
        first, = self.run_job(self.send(data, "jan.csv", account="Daily checking"))
        more = data + b"2026-01-03,Fare,-5,Z\n"
        second, = self.run_job(self.send(more, "more.csv", account=" Daily   CHECKING "))
        self.assertEqual((second["added"], second["skipped"]), (1, 2))
        self.assertEqual(first["new_account"], "Daily checking")
        self.assertIsNone(second.get("new_account"))
        with contextlib.closing(sqlite3.connect(self.cfg.bank_db)) as db:
            self.assertEqual(db.execute("SELECT name FROM accounts").fetchall(), [("Daily checking",)])
            self.assertEqual(db.execute("SELECT sum(amount_cents) FROM transactions").fetchone(), (1200,))
            self.assertEqual(db.execute("SELECT transaction_id FROM transactions ORDER BY date LIMIT 2").fetchall(), [
                ("file_1bb281f0c45db7b2e71b07f2004a9ece1366eb00225a6ef6893e56ffa501a6cd",),
                ("file_d2a2430aca1dd14d427d5a07be80a5af90ad2a978ab9d040777a156cff5c5154",)])

    def test_named_csv_uploads_separate_reused_references_and_retry(self):
        for name, amount in (("Daily", 1), ("Savings", 9)):
            data = f"Date,Description,Amount,Reference\n2026-01-01,Shop,-{amount},1\n".encode()
            for status in ("loaded", "duplicate"):
                got, = self.run_job(self.send(data, "export.csv", account=name))
                self.assertEqual(got["status"], status, got)
        with contextlib.closing(sqlite3.connect(self.cfg.bank_db)) as db:
            self.assertEqual(db.execute("SELECT accounts.name,amount_cents FROM transactions "
                                        "JOIN accounts USING(item_id,account_id) ORDER BY amount_cents").fetchall(),
                             [("Daily", 100), ("Savings", 900)])

    def test_balances_overlap_corrections_and_duplicate(self):
        from tests.test_statement_import import statement

        extra = "<STMTTRN><DTPOSTED>20240102<TRNAMT>-3<FITID>Y</STMTTRN>"
        for data, counts in [(statement(), (1, 0, 0)), (statement(balance="99"), (0, 0, 1)),
                             (statement(amount="16"), (0, 1, 0)), (statement(amount="16", extra=extra), (1, 0, 1))]:
            result, = self.run_job(self.send(data.encode(), "one.ofx"))
            self.assertEqual(result["status"], "loaded", result)
            self.assertEqual(result["accounts"], 1)
            self.assertEqual((result["added"], result.get("modified"), result["skipped"]), counts)
            self.assertEqual(result["transactions"], sum(counts))
        again, = self.run_job(self.send(data.encode(), "again.ofx"))
        self.assertEqual(again["status"], "duplicate")

    def test_backfill_does_not_replace_the_balance_through_the_upload_worker(self):
        from moneyhub_oss.source import MoneySource
        from tests.test_statement_import import statement

        for text, expected in [(statement(), 5000), (statement(date="20240101", balance="200"), 5000),
                               (statement(date="20260101", balance="49"), 4900),
                               (statement(date="20260201", balance="0"), 0)]:
            got, = self.run_job(self.send(text.encode(), "one.qfx"))
            self.assertEqual(got["status"], "loaded", got)
            with contextlib.closing(MoneySource(self.cfg.bank_db)) as money:
                self.assertEqual(money.accounts()[0]["current_cents"], expected)

    def test_a_lost_upload_gives_a_plain_error(self):
        rid = self.send(OFX, "statement.ofx")
        (uploads.inbox(self.cfg.data_dir) / f"{rid}.upload").unlink()
        got, = self.run_job(rid)
        self.assertEqual((got["status"], got["error"]), ("failed", uploads.LOST))

    def test_an_upload_another_importer_took_is_left_alone(self):
        rid = self.send(OFX, "statement.ofx")
        first, = self.run_job(rid)
        with mock.patch.object(uploads, "pending", return_value=[rid]):
            uploads.run(self.cfg)
        self.assertEqual(uploads.status(self.cfg.data_dir, rid), first)

    def test_old_results_are_forgotten(self):
        got, = self.run_job(self.send(OFX, "statement.ofx"))
        uploads.prune(self.cfg.data_dir, now_s=time.time() + uploads.KEEP_S + 60)
        self.assertIsNone(uploads.status(self.cfg.data_dir, got["id"]))


if __name__ == "__main__":
    unittest.main()
