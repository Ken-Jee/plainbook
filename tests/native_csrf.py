import argparse
import http.client
import json
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

import native_identity as identity

BINARY = None
OBSERVATIONS = []


def request(app, method, path, cookie, body=None, csrf=None, content_type='application/json', port=None):
    headers = {'Origin': f'http://localhost:{port or app.port}', 'Content-Type': content_type, 'Cookie': cookie}
    if csrf is not None:
        headers['X-CSRF-Token'] = csrf
    connection = http.client.HTTPConnection('localhost', port or app.port, timeout=10)
    try:
        payload = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        connection.request(method, path, payload, headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if raw else None
    finally:
        connection.close()


class SessionRequests(unittest.TestCase):
    def test_concurrent_initial_startups_share_request_tokens(self):
        for index in range(3):
            with self.subTest(instance=index), tempfile.TemporaryDirectory(prefix='session-startup-') as temporary:
                app = identity.Installation(Path(temporary), binary=BINARY)
                second = app.free_port()
                self.assertNotEqual(second, app.port)
                try:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        futures = [pool.submit(app.start), pool.submit(app.start, second)]
                        for future in futures:
                            future.result()
                    cookie = app.login()
                    token = app.api('GET', '/api/session', cookie=cookie)['csrf_token']
                    self.assertEqual(app.api('GET', '/api/session', cookie=cookie, port=second)['csrf_token'], token)
                    self.assertEqual(request(app, 'POST', '/api/logout', cookie, csrf=token, port=second)[0], 200)
                    for port in (app.port, second):
                        self.assertEqual(app.request('GET', '/api/session', cookie=cookie, port=port)[0], 401)
                    self.assertEqual(app.sql('SELECT owner_id,slug FROM folders GROUP BY owner_id,slug HAVING count(*)>1'), [])
                    OBSERVATIONS.append({'case': 'fresh concurrent startup', 'instance': index,
                                         'servers': 2, 'same_request_token': True, 'revoked_in_both': True})
                finally:
                    app.stop()

    def test_security_changes_need_tokens_and_bearer_upload_keeps_its_authority(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            app = identity.Installation(Path(temporary), binary=BINARY)
            try:
                app.start()
                cookie = app.login()
                for path, body in (
                    ('/api/agents/tokens', {'label': 'Synthetic reader', 'scopes': [{'data_type': 'accounts', 'mode': 'read'}]}),
                    ('/api/receipts/tokens', {'label': 'Synthetic upload'}),
                    ('/api/passkeys/pin', {'pin': identity.PASSWORD}),
                    ('/api/connections/plan', {'plan': 'unknown'}),
                ):
                    before = {route: app.api('GET', route, cookie=cookie)
                              for route in ('/api/agents/tokens', '/api/receipts/tokens', '/api/passkeys', '/api/connections')}
                    self.assertEqual(request(app, 'POST', path, cookie, body)[0], 403)
                    self.assertEqual({route: app.api('GET', route, cookie=cookie) for route in before}, before)
                upload_token = app.receipt(cookie)
                photo = (Path(identity.__file__).parent/'data/receipt-synthetic.jpg').read_bytes()
                status, _, raw = app.request('POST', '/api/receipts/upload', photo, cookie=cookie,
                                            bearer=upload_token, headers={'Content-Type': 'image/jpeg',
                                                                         'X-CSRF-Token': 'invalid'})
                self.assertEqual(status, 201)
                saved = json.loads(raw)
                self.assertEqual(app.sql('SELECT source FROM receipts WHERE id=?', (saved['id'],)), [('token',)])
                count = len(app.api('GET', '/api/receipts', cookie=cookie)['items'])
                status, _, _ = app.request('POST', '/api/receipts/upload', photo, cookie=cookie,
                                          bearer='invalid', headers={'Content-Type': 'image/jpeg'})
                self.assertEqual(status, 401)
                self.assertEqual(len(app.api('GET', '/api/receipts', cookie=cookie)['items']), count)
            finally:
                app.stop()

    def test_tokens_are_bound_to_the_session_and_installation(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            apps = []
            try:
                for name in ('first', 'second'):
                    root = Path(temporary)/name
                    root.mkdir()
                    app = identity.Installation(root, binary=BINARY)
                    apps.append(app)
                    app.start()
                app, other = apps
                cookie = app.login()
                token = app.api('GET', '/api/session', cookie=cookie)['csrf_token']
                second_cookie = app.login()
                second_token = app.api('GET', '/api/session', cookie=second_cookie)['csrf_token']
                other_token = other.api('GET', '/api/session', cookie=other.login())['csrf_token']
                self.assertNotEqual(token, second_token)
                self.assertNotEqual(token, other_token)
                before = app.api('GET', '/api/recurring', cookie=cookie)['bills']
                bill = {'label': 'Synthetic session-bound obligation', 'amount_cents': 137,
                        'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-19'}
                for supplied in ('', 'invalid', token[:-1], token+'extra', second_token, other_token):
                    with self.subTest(case='foreign or malformed token', length=len(supplied)):
                        self.assertEqual(request(app, 'POST', '/api/bills', cookie, bill, csrf=supplied)[0], 403)
                        self.assertEqual(app.api('GET', '/api/recurring', cookie=cookie)['bills'], before)
                self.assertEqual(request(app, 'POST', '/api/bills', second_cookie, bill, csrf=token)[0], 403)
                self.assertEqual(request(app, 'POST', '/api/bills', second_cookie, bill, csrf=second_token)[0], 201)
                self.assertEqual(len(app.api('GET', '/api/recurring', cookie=cookie)['bills']), len(before)+1)
                OBSERVATIONS.append({'case': 'session and installation isolation', 'refusals': 7,
                                     'positive_save': 201, 'rows_added': 1})
            finally:
                for app in apps:
                    app.stop()

    def test_tokens_survive_restart_and_share_revocation_between_processes(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            app = identity.Installation(Path(temporary), binary=BINARY)
            try:
                app.start()
                cookie = app.login()
                token = app.api('GET', '/api/session', cookie=cookie)['csrf_token']
                app.stop()
                app.start()
                self.assertEqual(app.api('GET', '/api/session', cookie=cookie)['csrf_token'], token)
                port = app.free_port()
                app.start(port)
                self.assertEqual(app.api('GET', '/api/session', cookie=cookie, port=port)['csrf_token'], token)
                self.assertEqual(request(app, 'POST', '/api/logout', cookie, csrf=token, port=port)[0], 200)
                for target in (app.port, port):
                    self.assertEqual(app.request('GET', '/api/session', cookie=cookie, port=target)[0], 401)
                    self.assertEqual(request(app, 'POST', '/api/bills', cookie, {}, csrf=token, port=target)[0], 401)
                fresh_cookie = app.login()
                fresh_token = app.api('GET', '/api/session', cookie=fresh_cookie)['csrf_token']
                self.assertNotEqual(fresh_token, token)
                self.assertEqual(request(app, 'POST', '/api/logout', fresh_cookie, csrf=token)[0], 403)
                self.assertEqual(app.request('GET', '/api/me', cookie=fresh_cookie)[0], 200)
                OBSERVATIONS.append({'case': 'restart, second process and logout',
                                     'revoked_processes': 2, 'old_token_cannot_logout_new_session': True})
            finally:
                app.stop()

    def test_explicit_no_auth_mode_has_no_session_token(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            app = identity.Installation(Path(temporary), binary=BINARY, no_auth=True)
            try:
                app.start()
                self.assertEqual(app.api('GET', '/api/session'), {'csrf_required': False, 'csrf_token': None})
                status, saved = request(app, 'POST', '/api/bills', '', {
                    'label': 'Synthetic development obligation', 'amount_cents': 99,
                    'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-20'})
                self.assertEqual(status, 201)
                bills = app.api('GET', '/api/recurring')['bills']
                self.assertEqual(next(row for row in bills if row['id'] == saved['id'])['amount_cents'], 99)
            finally:
                app.stop()

    def test_cookie_change_requires_session_request_token(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            app = identity.Installation(Path(temporary), binary=BINARY)
            try:
                app.start()
                cookie = app.login()
                before = app.api('GET', '/api/recurring', cookie=cookie)['bills']
                status, _ = request(app, 'POST', '/api/bills', cookie, {
                    'label': 'Synthetic obligation', 'amount_cents': 1299,
                    'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-18',
                })
                after = app.api('GET', '/api/recurring', cookie=cookie)['bills']
                OBSERVATIONS.append({'method': 'POST', 'path': '/api/bills', 'status': status,
                                     'bills_before': before, 'bills_after': after})
                self.assertEqual(status, 403)
                self.assertEqual(after, before, 'a refused edit must not add a bill')
                me = app.api('GET', '/api/session', cookie=cookie)
                self.assertTrue(me['csrf_required'])
                self.assertTrue(me['csrf_token'])
                status, saved = request(app, 'POST', '/api/bills', cookie, {
                    'label': 'Synthetic obligation', 'amount_cents': 1299,
                    'kind': 'bill', 'cadence': 'monthly', 'next_date': '2030-06-18',
                }, csrf=me['csrf_token'])
                self.assertEqual(status, 201)
                bills = app.api('GET', '/api/recurring', cookie=cookie)['bills']
                observed = next(row for row in bills if row['id'] == saved['id'])
                self.assertEqual(observed['amount_cents'], 1299)
                self.assertEqual(observed['next_date'], '2030-06-18')
            finally:
                app.stop()

    def test_logout_requires_request_token(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            app = identity.Installation(Path(temporary), binary=BINARY)
            try:
                app.start()
                cookie = app.login()
                me = app.api('GET', '/api/session', cookie=cookie)
                status, _ = request(app, 'POST', '/api/logout', cookie)
                OBSERVATIONS.append({'method': 'POST', 'path': '/api/logout', 'status': status})
                self.assertEqual(status, 403)
                self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 200)
                status, _ = request(app, 'POST', '/api/logout', cookie, csrf=me['csrf_token'])
                self.assertEqual(status, 200)
                self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 401)
            finally:
                app.stop()

    def test_cookie_upload_requires_request_token(self):
        with tempfile.TemporaryDirectory(prefix='session-request-') as temporary:
            app = identity.Installation(Path(temporary), binary=BINARY)
            try:
                app.start()
                cookie = app.login()
                photo = (Path(identity.__file__).parent/'data/receipt-synthetic.jpg').read_bytes()
                before = app.api('GET', '/api/receipts', cookie=cookie)['items']
                media = lambda: sorted(str(p.relative_to(app.root)) for p in (app.root/'data').rglob('*')
                                       if p.is_file() and p.suffix in ('.jpg', '.png', '.heic', '.pdf', '.part'))
                files_before = media()
                status, _ = request(app, 'POST', '/api/receipts/upload', cookie, photo,
                                    content_type='image/jpeg')
                OBSERVATIONS.append({'method': 'POST', 'path': '/api/receipts/upload', 'status': status})
                self.assertEqual(status, 403)
                self.assertEqual(app.api('GET', '/api/receipts', cookie=cookie)['items'], before)
                self.assertEqual(media(), files_before)
                csrf = app.api('GET', '/api/session', cookie=cookie)['csrf_token']
                status, _ = request(app, 'POST', '/api/receipts/upload', cookie, photo,
                                    csrf=csrf, content_type='image/jpeg')
                self.assertEqual(status, 201)
                self.assertEqual(len(app.api('GET', '/api/receipts', cookie=cookie)['items']), len(before) + 1)
            finally:
                app.stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    parser.add_argument('--out', type=Path)
    args, rest = parser.parse_known_args()
    BINARY = str(Path(args.binary).resolve())
    program = unittest.main(argv=['native_csrf', *rest], exit=False)
    if args.out:
        args.out.write_text(json.dumps({'tests': program.result.testsRun,
                                       'failures': len(program.result.failures),
                                       'errors': len(program.result.errors),
                                       'observations': OBSERVATIONS}, indent=2))
    raise SystemExit(not program.result.wasSuccessful())
