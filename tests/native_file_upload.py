"""Bank file upload against the native binary: the endpoint's checks, then the jobs worker's import.
Usage: PYTHONPATH=. python tests/native_file_upload.py path/to/moneyhub"""
import argparse
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from urllib.parse import urlencode

import native_identity as identity

BINARY = None
BANKS = Path(__file__).parent/'data/banks'
OFX = (BANKS/'ofx-qfx/statement.ofx').read_bytes()
NO_HEADER = (BANKS/'bank-no-header/statement.csv').read_bytes()
BAD_CSV = b'Item,Colour,Size\nshirt,blue,M\n'
PATH = '/api/files/upload'
LAYOUT = "We couldn't tell how this CSV is laid out. Choose your bank's layout and try again."


class FileUpload(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='file-upload-')
        cls.app = identity.Installation(Path(cls.tmp.name), binary=BINARY)
        cls.app.start()
        cls.cookie = cls.app.login()

    @classmethod
    def tearDownClass(cls):
        cls.app.stop()
        cls.tmp.cleanup()

    def upload(self, body=OFX, name='statement.ofx', preset=None, cookie=True, headers=None, account=None):
        query = urlencode({'name': name, **({'preset': preset} if preset else {}),
                           **({'account': account} if account else {})})
        code, _, raw = self.app.request('POST', f'{PATH}?{query}', body, cookie=self.cookie if cookie else None,
                                        headers={'Content-Type': 'application/octet-stream', **(headers or {})})
        return code, json.loads(raw) if raw else None

    def inbox(self):
        d = self.app.root/'data/file-uploads'
        return sorted(p.name for p in d.iterdir()) if d.is_dir() else []

    def worker_seen(self, ago_s=0):
        at = datetime.fromtimestamp(time.time() - ago_s, timezone.utc).replace(microsecond=0).isoformat()
        (self.app.root/'data/schedule.json').write_text(json.dumps({'jobs': {'uploads': {'at': at, 'state': 'ok'}}}))

    def worker(self, *ids):
        (self.app.root/'data/schedule.json').unlink(missing_ok=True)
        out = subprocess.run([self.app.binary, 'schedule', '--once', '--jobs', 'uploads'], env=self.app.env,
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f'"files": {len(ids)}', out.stdout)
        return [self.app.api('GET', f'{PATH}?id={i}', cookie=self.cookie) for i in ids]

    def test_a_file_of_an_account_the_bank_sync_has_is_pointed_out(self):
        self.worker_seen()
        code, got = self.upload(OFX.replace(b'xxxx1234', b'9900110420'), 'twice.ofx')
        self.assertEqual(code, 201, got)
        self.assertEqual(self.worker(got['id'])[0]['state'], 'done')
        with closing(sqlite3.connect(self.app.env['MONEYHUB_BANK_DB'])) as db, db:
            db.execute("INSERT INTO items(item_id,env,token_item,institution_name) VALUES('sync','production','','Northwind (synthetic)')")
            db.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at,mask) VALUES('sync-1','sync','Checking','depository','checking','2030-01-01','0420')")
        got = self.app.api('GET', '/api/accounts', cookie=self.cookie)
        self.assertEqual([s['last4'] for s in got['same_accounts']], ['0420'])
        self.assertNotIn('00110420', json.dumps(got))

    def test_refusals_keep_nothing(self):
        before = self.inbox()
        self.assertEqual(self.upload(cookie=False)[0], 401)
        self.assertEqual(self.upload(headers={'X-CSRF-Token': ''})[0], 403)
        self.assertEqual(self.upload(headers={'Origin': 'https://evil.example'})[0], 403)
        self.assertEqual(self.upload(headers={'Authorization': 'Bearer mhr_x'})[0], 401)
        self.assertEqual(self.upload(name='statement.pdf'), (415, {'error': 'send a CSV, OFX or QFX file'}))
        self.assertEqual(self.upload(body=b'Date,Description,Amount\n'), (415, {'error': 'the file is not the type it says'}))
        self.assertEqual(self.upload(body=b'%PDF-1.7\n%x', name='x.csv')[0], 415)
        self.assertEqual(self.upload(body=NO_HEADER, name='x.csv', preset='no-such-layout')[0], 400)
        self.assertEqual(self.upload(body=b'', name='x.csv')[0], 400)
        big = str(25 * 1024 * 1024 + 1)
        self.assertEqual(self.upload(body=b'x', name='x.csv', headers={'Content-Length': big}),
                         (413, {'error': 'a bank file can be at most 25 MB'}))
        self.assertEqual(self.inbox(), before)
        self.assertEqual(self.app.request('GET', f'{PATH}?id={"0" * 32}', cookie=self.cookie)[0], 404)
        self.assertEqual(self.app.request('GET', f'{PATH}?id={"0" * 32}')[0], 401)

    def test_csvs_require_an_account_and_corrections_are_not_duplicates(self):
        self.worker_seen()
        def send(amount, account=None):
            data = f"Date,Description,Amount,Reference\n2026-01-01,Shop,-{amount},1\n".encode()
            sent = self.upload(data, "purchases.csv", account=account)[1]
            return self.worker(sent["id"])[0]

        self.assertIn("account", send(1)["error"])
        for account, amount in [("Bank One", 1), ("Bank Two", 9)]:
            self.assertEqual(send(amount, account)["added"], 1)
            self.assertEqual(send(amount, account)["status"], "duplicate")
        corrected = send(16, "Bank One")
        self.assertEqual([corrected[k] for k in ("added", "modified", "skipped", "accounts")], [0, 1, 0, 1])

    def test_nickname_variants_overlap_and_name_the_new_account(self):
        self.worker_seen()
        data = b"Date,Description,Amount,Reference\n2026-01-01,Shop,-3,X\n2026-01-02,Cafe,-4,\n"
        first, = self.worker(self.upload(data, "jan.csv", account="Daily checking")[1]["id"])
        more = data + b"2026-01-03,Fare,-5,Z\n"
        second, = self.worker(self.upload(more, "more.csv", account="Daily   CHECKING")[1]["id"])
        self.assertEqual((second["added"], second["skipped"]), (1, 2))
        self.assertEqual(first["new_account"], "Daily checking")
        self.assertIsNone(second.get("new_account"))

    def test_statement_overlap_and_balance_changes(self):
        from tests.test_statement_import import statement

        self.worker_seen()
        extra = "<STMTTRN><DTPOSTED>20240102<TRNAMT>-3<FITID>Y</STMTTRN>"
        for data, counts in [(statement(), (1, 0, 0)), (statement(balance="99"), (0, 0, 1)),
                             (statement(amount="16"), (0, 1, 0)), (statement(amount="16", extra=extra), (1, 0, 1))]:
            sent = self.upload(data.encode(), "one.qfx")[1]
            got, = self.worker(sent["id"])
            self.assertEqual(got["status"], "loaded", got)
            self.assertEqual(got["accounts"], 1)
            self.assertEqual((got["added"], got["modified"], got["skipped"]), counts)
            self.assertEqual(got["transactions"], sum(counts))

    def test_upload_import_duplicate_and_layout_retry(self):
        self.worker_seen()
        code, sent = self.upload()
        self.assertEqual((code, sent['state'], sent['worker']), (201, 'queued', True))
        self.assertEqual(self.app.api('GET', f'{PATH}?id={sent["id"]}', cookie=self.cookie),
                         {'id': sent['id'], 'state': 'queued', 'worker': True})
        before = sum(len(i['accounts']) for i in self.app.api('GET', '/api/connections', cookie=self.cookie)['institutions'])
        got, = self.worker(sent['id'])
        self.assertEqual({k: got[k] for k in ('state', 'status', 'added', 'skipped', 'accounts', 'transactions', 'error', 'presets')},
                         {'state': 'done', 'status': 'loaded', 'added': 39, 'skipped': 0, 'accounts': 1,
                          'transactions': 39, 'error': None, 'presets': []})
        after = sum(len(i['accounts']) for i in self.app.api('GET', '/api/connections', cookie=self.cookie)['institutions'])
        self.assertEqual(after, before + 1)
        again, bad, headerless = self.worker(self.upload()[1]['id'], self.upload(BAD_CSV, 'export.csv')[1]['id'],
                                             self.upload(NO_HEADER, 'statement.csv')[1]['id'])
        self.assertEqual((again['status'], again['added']), ('duplicate', 0))
        for failed in (bad, headerless):
            self.assertEqual((failed['status'], failed['error']), ('failed', LAYOUT))
            self.assertIn('positional-no-header', failed['presets'])
        fixed, = self.worker(self.upload(NO_HEADER, 'statement.csv', 'positional-no-header', account='Daily')[1]['id'])
        self.assertEqual((fixed['status'], fixed['added']), ('loaded', 39))
        self.assertTrue(all(name.endswith('.result.json') for name in self.inbox()), self.inbox())

    def test_with_no_jobs_worker_the_app_imports_the_file_itself(self):
        self.worker_seen(ago_s=600)
        code, sent = self.upload(NO_HEADER, 'statement.csv', 'positional-no-header', account='Daily')
        self.assertEqual((code, sent['state'], sent['worker']), (201, 'queued', False))
        deadline = time.time() + 60
        while True:
            got = self.app.api('GET', f'{PATH}?id={sent["id"]}', cookie=self.cookie)
            if got['state'] == 'done' or time.time() > deadline:
                break
            time.sleep(0.3)
        self.assertEqual(got['state'], 'done', got)
        self.assertIn(got['status'], ('loaded', 'duplicate'), got)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    args, rest = parser.parse_known_args()
    BINARY = str(Path(args.binary).resolve())
    program = unittest.main(argv=['native_file_upload', *rest], exit=False)
    raise SystemExit(not program.result.wasSuccessful())
