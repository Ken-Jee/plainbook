import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

import native_identity as identity

BINARY = None
OBSERVATIONS = []


def until(predicate, description):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(.01)
    raise AssertionError(description)


class Publication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='publication-')
        self.app = identity.Installation(Path(self.tmp.name), binary=BINARY)
        self.app.start()
        self.second = self.app.free_port()
        self.app.start(self.second)
        self.cookie = self.app.login()
        self.csrf = self.app.api('GET', '/api/session', cookie=self.cookie)['csrf_token']
        self.connections = []

    def tearDown(self):
        for connection in self.connections:
            connection.close()
        self.app.stop()
        self.tmp.cleanup()

    def slow_upload(self, bearer=None):
        photo = (Path(identity.__file__).parent/'data/receipt-synthetic.jpg').read_bytes()
        connection = http.client.HTTPConnection('127.0.0.1', self.app.port, timeout=10)
        self.connections.append(connection)
        connection.putrequest('POST', '/api/receipts/upload', skip_host=True)
        for name, value in {'Host': f'localhost:{self.app.port}', 'Origin': self.app.base, 'Cookie': self.cookie,
                            'X-CSRF-Token': self.csrf, 'Content-Type': 'image/jpeg',
                            'Content-Length': str(len(photo)),
                            **({'Authorization': 'Bearer '+bearer} if bearer else {})}.items():
            connection.putheader(name, value)
        connection.endheaders()
        connection.send(photo[:12])
        until(lambda: list((self.app.root/'data').rglob('*.part')), 'upload did not reach receive')
        return connection, photo[12:]

    def media(self):
        return sorted(str(p.relative_to(self.app.root)) for p in (self.app.root/'data').rglob('*')
                      if p.is_file() and p.suffix in ('.jpg', '.png', '.pdf', '.heic', '.part'))

    def test_logout_wins_during_cookie_upload_and_after_restart(self):
        before = self.app.api('GET', '/api/receipts', cookie=self.cookie)['items']
        media = self.media()
        connection, remaining = self.slow_upload()
        self.app.api('POST', '/api/logout', {}, cookie=self.cookie, port=self.second,
                     headers={'Origin': f'http://localhost:{self.second}'})
        connection.send(remaining)
        response = connection.getresponse()
        raw = response.read()
        self.assertEqual(response.status, 401, raw)
        self.assertEqual(self.media(), media)
        fresh = self.app.login(port=self.second)
        self.assertEqual(self.app.api('GET', '/api/receipts', cookie=fresh)['items'], before)
        self.app.stop()
        self.app.start()
        self.assertEqual(self.app.request('GET', '/api/accounts', cookie=self.cookie)[0], 401)
        self.assertEqual(self.app.api('GET', '/api/receipts', cookie=fresh)['items'], before)
        OBSERVATIONS.append({'case': 'logout wins slow upload', 'servers': 2,
                             'status': response.status, 'published_files': 0, 'new_rows': 0,
                             'restart_denial': True})

    def test_token_revoke_wins_during_bearer_upload(self):
        token = self.app.receipt(self.cookie)
        token_id = self.app.sql('SELECT id FROM device_tokens ORDER BY id DESC LIMIT 1')[0][0]
        before = self.app.api('GET', '/api/receipts', cookie=self.cookie)['items']
        media = self.media()
        connection, remaining = self.slow_upload(token)
        self.app.api('POST', f'/api/receipts/tokens/{token_id}/revoke', {},
                     cookie=self.cookie, port=self.second,
                     headers={'Origin': f'http://localhost:{self.second}'})
        connection.send(remaining)
        response = connection.getresponse()
        raw = response.read()
        self.assertEqual(response.status, 401, raw)
        self.assertEqual(self.media(), media)
        self.assertEqual(self.app.api('GET', '/api/receipts', cookie=self.cookie)['items'], before)
        OBSERVATIONS.append({'case': 'token revoke wins slow upload', 'servers': 2,
                             'status': response.status, 'published_files': 0, 'new_rows': 0})

    def test_publication_wins_before_logout_is_not_recalled(self):
        connection, remaining = self.slow_upload()
        connection.send(remaining)
        response = connection.getresponse()
        saved = json.loads(response.read())
        self.assertEqual(response.status, 201, saved)
        self.app.api('POST', '/api/logout', {}, cookie=self.cookie, port=self.second,
                     headers={'Origin': f'http://localhost:{self.second}'})
        fresh = self.app.login(port=self.second)
        ids = [row['id'] for row in self.app.api('GET', '/api/receipts', cookie=fresh)['items']]
        self.assertIn(saved['id'], ids)
        self.assertEqual(len([p for p in self.media() if p.endswith('.jpg')]), 1)
        self.assertFalse(any(p.endswith('.part') for p in self.media()))
        OBSERVATIONS.append({'case': 'publication wins', 'status': 201, 'row_retained': True,
                             'file_retained': True, 'recall_claimed': False})

    def test_logout_wins_before_slow_financial_body_completes(self):
        before = self.app.api('GET', '/api/recurring', cookie=self.cookie)['bills']
        bill = {'label': 'Synthetic denied obligation', 'amount_cents': 137,
                'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-19'}
        data = json.dumps(bill).encode()
        connection = http.client.HTTPConnection('127.0.0.1', self.app.port, timeout=10)
        self.connections.append(connection)
        connection.putrequest('POST', '/api/bills', skip_host=True)
        for name, value in {'Host': f'localhost:{self.app.port}', 'Origin': self.app.base,
                            'Cookie': self.cookie, 'X-CSRF-Token': self.csrf,
                            'Content-Type': 'application/json', 'Content-Length': str(len(data))}.items():
            connection.putheader(name, value)
        connection.endheaders()
        connection.send(data[:1])
        self.app.api('POST', '/api/logout', {}, cookie=self.cookie, port=self.second,
                     headers={'Origin': f'http://localhost:{self.second}'})
        connection.send(data[1:])
        response = connection.getresponse()
        raw = response.read()
        self.assertEqual(response.status, 401, raw)
        fresh = self.app.login()
        self.assertEqual(self.app.api('GET', '/api/recurring', cookie=fresh)['bills'], before)
        OBSERVATIONS.append({'case': 'logout wins slow financial body', 'status': 401, 'new_rows': 0})

    def test_missing_grant_binding_during_receive_denies_publication(self):
        token = self.app.receipt(self.cookie)
        before = self.app.api('GET', '/api/receipts', cookie=self.cookie)['items']
        media = self.media()
        connection, remaining = self.slow_upload(token)
        self.app.sql("DELETE FROM access_grants WHERE kind='receipt'")
        connection.send(remaining)
        response = connection.getresponse()
        raw = response.read()
        self.assertEqual(response.status, 401, raw)
        self.assertEqual(self.media(), media)
        self.assertEqual(self.app.api('GET', '/api/receipts', cookie=self.cookie)['items'], before)
        OBSERVATIONS.append({'case': 'grant binding withdrawn during receive', 'status': 401,
                             'new_rows': 0, 'published_files': 0})

    def test_publication_lock_error_leaves_no_file_or_row(self):
        before = self.app.api('GET', '/api/receipts', cookie=self.cookie)['items']
        media = self.media()
        connection, remaining = self.slow_upload()
        lock = self.app.root/'data/identity.lock'
        lock.unlink()
        lock.mkdir()
        try:
            connection.send(remaining)
            response = connection.getresponse()
            raw = response.read()
            self.assertEqual(response.status, 500, raw)
            self.assertEqual(self.media(), media)
        finally:
            lock.rmdir()
        self.assertEqual(self.app.api('GET', '/api/receipts', cookie=self.cookie)['items'], before)
        OBSERVATIONS.append({'case': 'publication lock unavailable', 'status': 500,
                             'new_rows': 0, 'published_files': 0})

    def test_write_holds_fence_until_commit_before_logout(self):
        bill = {'label': 'Synthetic ordered obligation', 'amount_cents': 137,
                'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-19'}
        before = self.app.api('GET', '/api/recurring', cookie=self.cookie)['bills']
        with sqlite3.connect(self.app.root/'data/hub.sqlite') as db, \
                (self.app.root/'data/identity.lock').open('rb') as probe, \
                ThreadPoolExecutor(max_workers=2) as pool:
            db.execute('BEGIN IMMEDIATE')
            write = pool.submit(self.app.request, 'POST', '/api/bills', bill, self.cookie,
                                headers={'X-CSRF-Token': self.csrf})

            def held():
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
                fcntl.flock(probe, fcntl.LOCK_UN)
                return False

            try:
                until(held, 'financial write did not take cross-process publication fence')
                logout = pool.submit(self.app.request, 'POST', '/api/logout', {}, self.cookie,
                                     port=self.second, headers={'X-CSRF-Token': self.csrf,
                                                               'Origin': f'http://localhost:{self.second}'})
                self.assertFalse(write.done())
                self.assertFalse(logout.done())
            finally:
                db.rollback()
            self.assertEqual(write.result(timeout=10)[0], 201)
            self.assertEqual(logout.result(timeout=10)[0], 200)
        fresh = self.app.login()
        after = self.app.api('GET', '/api/recurring', cookie=fresh)['bills']
        self.assertEqual(len(after), len(before)+1)
        self.assertEqual(next(row for row in after if row['label'] == bill['label'])['amount_cents'], 137)
        self.assertEqual(self.app.request('GET', '/api/accounts', cookie=self.cookie)[0], 401)
        OBSERVATIONS.append({'case': 'financial commit wins fence before logout', 'servers': 2,
                             'save': 201, 'logout': 200, 'new_rows': 1, 'cents': 137})

    def test_read_plugin_cli_and_concurrent_write_both_complete(self):
        self.app.stop()
        plugin = '''import os,subprocess,time
from pathlib import Path
def handler(view,query):
 root=Path(ROOT)
 (root/"ready").touch()
 deadline=time.monotonic()+6
 while not (root/"release").exists():
  if time.monotonic()>deadline: return {"barrier_timeout":True}
  time.sleep(.01)
 env=os.environ.copy();env["MONEYHUB_PLUGINS"]=""
 try:
  result=subprocess.run([BINARY,"subs-list","--json"],env=env,capture_output=True,text=True,timeout=4)
  return {"completed":True,"exit":result.returncode}
 except subprocess.TimeoutExpired:
  return {"completed":False}
def register(registry):
 registry.add_route("concurrent-read",handler,permission="owner.financial.read")
'''
        # The plugin host passes no custom environment, so the paths are written into the module.
        plugin = f'ROOT={str(self.app.root)!r}\nBINARY={str(BINARY)!r}\n' + plugin
        (self.app.root/'synthetic_concurrent_plugin.py').write_text(plugin)
        self.app.env.update(MONEYHUB_PLUGINS='synthetic_concurrent_plugin',
                            PYTHONPATH=str(self.app.root)+':'+str(Path(identity.__file__).resolve().parents[1]))
        self.app.start()
        cookie = self.app.login()
        csrf = self.app.api('GET', '/api/session', cookie=cookie)['csrf_token']
        before = self.app.api('GET', '/api/accounts', cookie=cookie)
        bills = self.app.api('GET', '/api/recurring', cookie=cookie)['bills']
        bill = {'label': 'Synthetic concurrent obligation', 'amount_cents': 137,
                'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-19'}
        with ThreadPoolExecutor(max_workers=2) as pool, \
                (self.app.root/'data/identity.lock').open('rb') as probe:
            read = pool.submit(self.app.api, 'GET', '/api/plugins/concurrent-read', cookie=cookie)
            until(lambda: (self.app.root/'ready').exists(), 'plugin did not reach barrier')
            write = pool.submit(self.app.request, 'POST', '/api/bills', bill, cookie,
                                headers={'X-CSRF-Token': csrf})
            deadline = time.monotonic()+1
            while time.monotonic() < deadline:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    break
                fcntl.flock(probe, fcntl.LOCK_UN)
                time.sleep(.01)
            (self.app.root/'release').touch()
            result = read.result(timeout=10)
            self.assertEqual(write.result(timeout=10)[0], 201)
        self.assertEqual(result, {'completed': True, 'exit': 0})
        self.assertEqual(self.app.api('GET', '/api/accounts', cookie=cookie), before)
        after = self.app.api('GET', '/api/recurring', cookie=cookie)['bills']
        self.assertEqual(len(after), len(bills)+1)
        self.assertEqual(next(row for row in after if row['label']==bill['label'])['amount_cents'], 137)
        OBSERVATIONS.append({'case': 'concurrent declared read plugin CLI and write',
                             'completed': True, 'exit': 0, 'save': 201,
                             'new_rows': 1, 'cents': 137, 'accounts_unchanged': True})

    def test_declared_read_plugin_can_use_existing_read_only_cli(self):
        self.app.stop()
        plugin = '''import os,subprocess
def handler(view,query):
 env=os.environ.copy();env["MONEYHUB_PLUGINS"]=""
 try:
  result=subprocess.run([BINARY,"subs-list","--json"],env=env,capture_output=True,text=True,timeout=4)
  return {"completed":True,"exit":result.returncode}
 except subprocess.TimeoutExpired:
  return {"completed":False}
def register(registry):
 registry.add_route("nested-read",handler,permission="owner.financial.read")
'''
        plugin = f'BINARY={str(BINARY)!r}\n' + plugin
        (self.app.root/'synthetic_publication_plugin.py').write_text(plugin)
        self.app.env.update(MONEYHUB_PLUGINS='synthetic_publication_plugin',
                            PYTHONPATH=str(self.app.root)+':'+str(Path(identity.__file__).resolve().parents[1]))
        self.app.start()
        cookie = self.app.login()
        before = self.app.api('GET', '/api/accounts', cookie=cookie)
        result = self.app.api('GET', '/api/plugins/nested-read', cookie=cookie)
        self.assertEqual(result, {'completed': True, 'exit': 0})
        self.assertEqual(self.app.api('GET', '/api/accounts', cookie=cookie), before)
        OBSERVATIONS.append({'case': 'declared read plugin nested read CLI',
                             'completed': True, 'exit': 0, 'accounts_unchanged': True})


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    parser.add_argument('--out', type=Path)
    args, rest = parser.parse_known_args()
    BINARY = str(Path(args.binary).resolve())
    program = unittest.main(argv=['native_publication', *rest], exit=False)
    if args.out:
        args.out.write_text(json.dumps({'tests': program.result.testsRun,
                                       'failures': len(program.result.failures),
                                       'errors': len(program.result.errors),
                                       'observations': OBSERVATIONS}, indent=2))
    raise SystemExit(not program.result.wasSuccessful())
