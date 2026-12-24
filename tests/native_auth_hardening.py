"""Sign-in and session hardening, checked against the native binary.

Usage: python tests/native_auth_hardening.py path/to/moneyhub [-k pattern]
Runs on loopback ports only, with synthetic data.
"""
import argparse
import base64
import hashlib
import http.client
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest

import native_identity as identity

PASSWORD = identity.PASSWORD
BILL = {'label': 'Synthetic hardening obligation', 'amount_cents': 321, 'kind': 'bill',
        'cadence': 'monthly', 'next_date': '2030-06-21'}


def weak_hash(n, salt=b'0123456789abcdef', length=32):
    digest = hashlib.scrypt(PASSWORD.encode(), salt=salt, n=n, r=8, p=1, dklen=length, maxmem=1 << 26)
    return f'scrypt${n}$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}'


class Flood(threading.Thread):
    """Wrong guesses from ever-changing addresses, as fast as the server answers."""
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app, self.halt, self.codes = app, threading.Event(), []

    def run(self):
        i = 0
        while not self.halt.is_set():
            i += 1
            forwarded = f'198.51.{i // 250 % 250}.{i % 250 + 1}'
            self.codes.append(self.app.request('POST', '/api/login', {'password': 'flood guess'},
                                               headers={'X-Forwarded-For': forwarded})[0])

    def __enter__(self):
        self.start()
        deadline = time.monotonic() + 60
        while 429 not in self.codes:
            assert time.monotonic() < deadline, 'the flood never tripped the install-wide limit'
            time.sleep(.05)
        return self

    def __exit__(self, *exc):
        self.halt.set()
        self.join(30)


class Hardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='auth-hardening-')
        self.apps = []

    def tearDown(self):
        for app in self.apps:
            app.stop()
        self.tmp.cleanup()

    def app(self, name='a', **kw):
        root = Path(self.tmp.name)/name
        root.mkdir()
        app = identity.Installation(root, **kw)
        self.apps.append(app)
        return app

    def log(self, app):
        return (app.root/'server.log').read_text()

    def wrong(self, app, forwarded=None, password='not the password'):
        headers = {'X-Forwarded-For': forwarded} if forwarded else {}
        return app.request('POST', '/api/login', {'password': password}, headers=headers)

    # H2
    def test_no_sign_in_answers_only_direct_loopback_requests(self):
        app = self.app(no_auth=True)
        app.start()
        self.assertIn('WARNING: sign-in is off', self.log(app))
        for host in ('localhost:%d' % app.port, '127.0.0.1:%d' % app.port, '[::1]:%d' % app.port):
            self.assertEqual(app.request('GET', '/api/me', headers={'Host': host})[0], 200, host)
        before = app.api('GET', '/api/recurring')['bills']
        for headers in ({'Host': 'evil.example:%d' % app.port, 'Origin': 'http://evil.example:%d' % app.port},
                        {'Host': 'evil.example'},
                        {'X-Forwarded-For': '192.0.2.1'}, {'Forwarded': 'for=192.0.2.1'},
                        {'X-Forwarded-Proto': 'https'}, {'X-Forwarded-Host': 'hub.example.com'}):
            with self.subTest(headers=headers):
                code, _, raw = app.request('GET', '/api/me', headers=headers)
                self.assertEqual(code, 403)
                error = json.loads(raw)['error']
                if 'Host' in headers:
                    self.assertEqual(error, 'cross-site request refused')
                else:
                    self.assertIn('without sign-in', error)
                self.assertEqual(app.request('POST', '/api/bills', BILL, headers=headers)[0], 403)
                self.assertEqual(app.request('POST', '/api/agents/tokens', {'label': 'x', 'scopes': []}, headers=headers)[0], 403)
        self.assertEqual(app.api('GET', '/api/recurring')['bills'], before)
        self.assertEqual(app.request('GET', '/api/health', headers={'Host': 'evil.example'})[0], 200)
        self.assertEqual(app.request('GET', '/logos/0123456789abcdef.png',
                                     headers={'Host': 'evil.example', 'Authorization': 'Bearer made-up'})[0], 403)

    def test_configured_origin_limits_browser_host_names(self):
        app = self.app()
        app.start()
        evil = {'Host': 'evil.example', 'Origin': 'http://evil.example'}
        self.assertEqual(app.request('GET', '/', headers=evil)[0], 403)
        self.assertEqual(app.request('POST', '/api/login', {'password': 'guess'}, headers=evil)[0], 403)
        self.assertEqual(app.sql('SELECT count(*) FROM login_attempts'), [(0,)], 'refused before counting')
        cookie = app.login()
        token = app.grant(cookie)
        self.assertEqual(app.request('GET', '/api/me', cookie=cookie, headers=evil)[0], 403)
        self.assertEqual(app.request('GET', '/api/agent/v1/tools', bearer=token, headers=evil)[0], 200,
                         'bearer keys are not tied to host names')

    # H1
    def test_ipv6_counts_by_slash_64_and_survives_restart(self):
        app = self.app()
        app.env['MONEYHUB_TRUSTED_PROXY'] = '1'
        app.start()
        for i in range(1, 5):
            self.assertEqual(self.wrong(app, f'2001:db8:1:2::{i}')[0], 401)
        code, headers, _ = self.wrong(app, '2001:db8:1:2:ffff::5')
        self.assertEqual(code, 429)
        code, _, _ = self.wrong(app, '2001:db8:1:2::99', PASSWORD)
        self.assertEqual(code, 429, 'the right password from the same /64 waits too')
        self.assertEqual(self.wrong(app, '2001:db8:1:3::1', PASSWORD)[0], 200, 'the next /64 is separate')
        self.assertIn('wrong password from 2001:db8:1:2::/64', self.log(app))
        app.stop()
        app.start()
        self.assertEqual(self.wrong(app, '2001:db8:1:2::7', PASSWORD)[0], 429, 'the lock is kept in the store')

    def test_install_wide_limit_slows_every_address_but_not_existing_sign_ins(self):
        app = self.app()
        app.env['MONEYHUB_TRUSTED_PROXY'] = '1'
        app.start()
        cookie = app.login()
        for i in range(19):
            self.assertEqual(self.wrong(app, f'198.51.100.{i}')[0], 401, i)
        code, headers, _ = self.wrong(app, '198.51.100.200')
        self.assertEqual(code, 429, 'the 20th miss from 20 addresses starts the install-wide gap')
        self.assertLessEqual(int(headers['retry-after']), 5)
        code, headers, _ = self.wrong(app, '203.0.113.5', PASSWORD)
        self.assertEqual(code, 429, 'a fresh address waits as well')
        self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 200, 'signed-in browsers keep working')
        self.assertEqual(app.sql("SELECT failures FROM login_attempts WHERE ip='*'"), [(20,)])
        time.sleep(int(headers['retry-after']) + 0.5)
        self.assertEqual(self.wrong(app, '203.0.113.5', PASSWORD)[0], 200, 'one attempt per gap still gets in')

    def sign_in(self, app, forwarded, password=PASSWORD, device=None):
        """POST /api/login keeping every Set-Cookie line; returns (status, {name: value}, lines)."""
        headers = {'Origin': app.base, 'Host': 'localhost:%d' % app.port, 'Content-Type': 'application/json',
                   'X-Forwarded-For': forwarded}
        if device:
            headers['Cookie'] = 'mh_device=' + device
        connection = http.client.HTTPConnection('127.0.0.1', app.port, timeout=30)
        connection.request('POST', '/api/login', json.dumps({'password': password}).encode(), headers)
        response = connection.getresponse()
        lines = response.headers.get_all('Set-Cookie') or []
        response.read()
        connection.close()
        return response.status, {line.split('=', 1)[0]: line.split(';')[0].split('=', 1)[1] for line in lines}, lines

    def wait_out_the_gap(self, app):
        """After a flood stops, wait until one password check is allowed again."""
        time.sleep(5.5)

    def test_a_known_browser_signs_in_during_a_flood_and_unknown_ones_wait(self):
        app = self.app()
        app.env['MONEYHUB_TRUSTED_PROXY'] = '1'
        app.start()
        code, cookies, lines = self.sign_in(app, '203.0.113.5')
        self.assertEqual(code, 200)
        device = cookies['mh_device']
        line = next(line for line in lines if line.startswith('mh_device='))
        for part in ('HttpOnly', 'SameSite=Strict', 'Path=/api', 'Max-Age=34560000'):
            self.assertIn(part, line)
        self.assertNotIn('Secure', line, 'plain http on loopback')
        self.assertTrue(lines[-1].startswith('mh_session='), 'the session cookie comes last')
        with Flood(app) as flood:
            for i in range(3):
                code, _, _ = self.sign_in(app, f'203.0.113.{60 + i}')
                self.assertEqual(code, 429, 'an unknown browser with the right password still waits')
                time.sleep(1)
            self.assertEqual(self.sign_in(app, '203.0.113.5')[0], 429, 'a known address alone is not enough')
            self.assertEqual(self.sign_in(app, '203.0.113.70', device='1.' + '0'*32 + '.AAAA')[0], 429, 'a forged cookie')
            took = []
            for i in range(4):
                start = time.monotonic()
                code, cookies, _ = self.sign_in(app, f'203.0.113.{80 + i}', device=device)
                took.append(time.monotonic() - start)
                self.assertEqual(code, 200, f'the known browser gets in, attempt {i}')
                self.assertIn('mh_device', cookies, 'and gets a fresh known-device cookie')
                time.sleep(1.5)
            self.assertLess(max(took), 5, took)
            misses = app.sql("SELECT failures FROM login_attempts WHERE ip='*'")[0][0]
            self.assertGreater(misses, 20, 'the flood kept being checked (one guess per gap) the whole time')
            codes = [self.sign_in(app, '203.0.113.90', 'wrong guess', device=device)[0] for _ in range(5)]
            self.assertEqual(codes, [401, 401, 401, 401, 429], 'the per-address lock still applies to a known browser')
            self.assertEqual(self.sign_in(app, '203.0.113.90', device=device)[0], 429)
        self.assertGreater(flood.codes.count(429), 50, 'the flood itself stayed slowed')
        self.assertIn('wrong password from 198.51.', self.log(app))

    def test_revoke_all_and_password_change_forget_known_browsers(self):
        app = self.app()
        app.env['MONEYHUB_TRUSTED_PROXY'] = '1'
        app.start()
        code, cookies, _ = self.sign_in(app, '203.0.113.5')
        device, session = cookies['mh_device'], 'mh_session=' + cookies['mh_session']
        with Flood(app):
            self.assertEqual(self.sign_in(app, '203.0.113.6', device=device)[0], 200)
            csrf = app.api('GET', '/api/session', cookie=session)['csrf_token']
            code, _, _ = app.request('POST', '/api/logout', {'everywhere': True}, cookie=session,
                                     headers={'X-CSRF-Token': csrf})
            self.assertEqual(code, 200)
            self.assertEqual(self.sign_in(app, '203.0.113.7', device=device)[0], 429, 'sign out everywhere forgets it')
        self.wait_out_the_gap(app)
        code, cookies, _ = self.sign_in(app, '203.0.113.8')
        self.assertEqual(code, 200)
        device = cookies['mh_device']
        self.assertIn('ended', app.cli('sessions', 'revoke-all'))
        with Flood(app):
            self.assertEqual(self.sign_in(app, '203.0.113.9', device=device)[0], 429, 'sessions revoke-all forgets it')
        self.wait_out_the_gap(app)
        code, cookies, _ = self.sign_in(app, '203.0.113.10')
        self.assertEqual(code, 200)
        device = cookies['mh_device']
        app.stop()
        app.env['MONEYHUB_PASSWORD'] = 'a different synthetic password'
        app.start()
        with Flood(app):
            self.assertEqual(self.sign_in(app, '203.0.113.11', 'a different synthetic password', device=device)[0], 429,
                             'a password change forgets it')
        self.wait_out_the_gap(app)
        code, cookies, _ = self.sign_in(app, '203.0.113.12', 'a different synthetic password')
        self.assertEqual(code, 200)
        with Flood(app):
            self.assertEqual(self.sign_in(app, '203.0.113.13', 'a different synthetic password',
                                          device=cookies['mh_device'])[0], 200, 'the new cookie works')

    def test_local_only_refuses_a_public_origin_more_proxy_headers_and_odd_hosts(self):
        app = self.app(no_auth=True)
        port = app.free_port()
        for origin in ('https://hub.example.com', 'http://192.0.2.4:%d' % port):
            with self.subTest(origin=origin):
                result = subprocess.run([app.binary, 'serve', '--bind', '127.0.0.1', '--port', str(port)],
                                        env=dict(app.env, MONEYHUB_ORIGIN=origin), capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('must never sit behind a proxy', result.stderr)
        app.env['MONEYHUB_ORIGINS'] = 'https://agent.example'  # an agent page's origin, not an address of this app
        app.start()
        for header in ('Via', 'X-Forwarded-Server', 'X-Forwarded-Port', 'CF-Connecting-IP', 'True-Client-IP'):
            with self.subTest(header=header):
                code, _, raw = app.request('GET', '/api/me', headers={header: '1.1 proxy'})
                self.assertEqual(code, 403)
                self.assertIn('without sign-in', json.loads(raw)['error'])
        for host in ('[::1]evil.com', '[::1].evil.com:80', '[::1]:%devil' % app.port, 'localhost:', 'localhost:80:80'):
            with self.subTest(host=host):
                self.assertEqual(app.request('GET', '/api/me', headers={'Host': host})[0], 403)
        self.assertEqual(app.request('GET', '/api/me', headers={'Host': '[::1]:%d' % app.port})[0], 200)

    # M1, L2
    def test_password_change_ends_sessions_and_sessions_have_limits(self):
        app = self.app()
        app.start()
        cookie = app.login()
        code, headers, _ = app.request('POST', '/api/login', {'password': PASSWORD})
        self.assertIn('Max-Age=7776000', headers['set-cookie'])
        issued, expires = app.sql('SELECT issued_at,expires_at FROM access_sessions')[0]
        self.assertEqual(expires - issued, 30*86400)
        app.stop()
        app.start()
        self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 200, 'a restart keeps sign-ins')
        app.stop()
        app.env['MONEYHUB_PASSWORD'] = 'a different synthetic password'
        app.start()
        self.assertIn('every existing sign-in was ended', self.log(app))
        self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 401)
        code, headers, _ = app.request('POST', '/api/login', {'password': 'a different synthetic password'})
        self.assertEqual(code, 200)
        fresh = headers['set-cookie'].split(';')[0]
        self.assertEqual(app.request('GET', '/api/me', cookie=fresh)[0], 200)
        out = app.cli('sessions', 'revoke-all')
        self.assertIn('ended', out)
        self.assertEqual(app.request('GET', '/api/me', cookie=fresh)[0], 401)
        app.stop()
        app.sql("INSERT INTO login_attempts VALUES('192.0.2.50',1,'2020-01-01T00:00:00+00:00','2020-01-01T00:00:00+00:00',NULL)")
        revoked = app.sql('SELECT count(*) FROM access_sessions WHERE revoked_at IS NOT NULL')[0][0]
        self.assertGreater(revoked, 0)
        app.sql('UPDATE access_sessions SET revoked_at=revoked_at-2*86400')
        app.start()
        self.assertEqual(app.sql("SELECT count(*) FROM login_attempts WHERE ip='192.0.2.50'"), [(0,)])
        self.assertEqual(app.sql('SELECT count(*) FROM access_sessions'), [(0,)], 'old revoked sign-ins are deleted')

    def test_sign_out_everywhere(self):
        app = self.app()
        app.start()
        first, second = app.login(), app.login()
        self.assertEqual(app.request('POST', '/api/logout', {'everywhere': True})[0], 401, 'needs a sign-in')
        csrf = app.api('GET', '/api/session', cookie=first)['csrf_token']
        self.assertEqual(app.request('POST', '/api/logout', {'everywhere': True}, cookie=first,
                                     headers={'X-CSRF-Token': 'invalid'})[0], 403)
        self.assertEqual(app.request('GET', '/api/me', cookie=second)[0], 200)
        code, headers, raw = app.request('POST', '/api/logout', {'everywhere': True}, cookie=first,
                                         headers={'X-CSRF-Token': csrf})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)['ended'], 2)
        for cookie in (first, second):
            self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 401)

    def test_help_lists_the_sessions_command(self):
        app = self.app()
        self.assertIn('sessions', app.cli('--help'))
        self.assertIn('revoke-all', app.cli('sessions', '--help'))

    # M2, L5
    def test_pin_and_hash_rules(self):
        app = self.app()
        app.env.pop('MONEYHUB_PASSWORD')
        app.env['MONEYHUB_PIN'] = '4242'
        port = app.free_port()
        result = subprocess.run([app.binary, 'serve', '--bind', '0.0.0.0', '--port', str(port)], env=app.env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('MONEYHUB_PIN must be at least 8 characters', result.stderr)
        app.start()
        self.assertIn('PIN is shorter than 8 characters', self.log(app))
        code, headers, _ = app.request('POST', '/api/login', {'pin': '4242'})
        self.assertEqual(code, 200)
        cookie = headers['set-cookie'].split(';')[0]
        self.assertEqual(app.request('GET', '/api/me', cookie=cookie)[0], 200)
        self.assertEqual(app.request('GET', '/api/me', cookie=cookie, headers={'X-Forwarded-For': '192.0.2.1'})[0], 403)
        app.stop()
        for supplied, message in ((weak_hash(4096), '16384'), (weak_hash(16384, length=8), '32 bytes'),
                                  (weak_hash(16384, salt=b'tiny'), 'salt')):
            with self.subTest(message=message):
                app.env.update(MONEYHUB_PASSWORD_HASH=supplied)
                result = subprocess.run([app.binary, 'serve', '--bind', '127.0.0.1', '--port', str(port)],
                                        env=app.env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
        app.env['MONEYHUB_PASSWORD_HASH'] = weak_hash(16384)
        app.start()
        app.login()
        made = subprocess.run([app.binary, 'passwd-hash'], input=PASSWORD, env=app.env, capture_output=True,
                              text=True, timeout=30)
        self.assertTrue(made.stdout.startswith('scrypt$131072$8$1$'), made.stdout)

    # L6
    def test_confirm_password_uses_the_persistent_lockout(self):
        app = self.app()
        app.start()
        cookie = app.login()
        codes = [app.request('POST', '/api/passkeys/pin', {'pin': 'not it'}, cookie=cookie)[0] for _ in range(5)]
        self.assertEqual(codes, [403, 403, 403, 403, 429])
        self.assertEqual(app.request('POST', '/api/passkeys/pin', {'pin': PASSWORD}, cookie=cookie)[0], 429)
        app.stop()
        app.start()
        self.assertEqual(app.request('POST', '/api/passkeys/pin', {'pin': PASSWORD}, cookie=cookie)[0], 429)
        self.assertEqual(app.request('POST', '/api/login', {'password': PASSWORD})[0], 429, 'one lock for both')

    def test_passkey_steps_say_password_or_pin_like_the_sign_in_screen(self):
        for mode, word in (('password', 'password'), ('pin', 'PIN')):
            with self.subTest(mode=mode):
                app = self.app(mode)
                if mode == 'pin':
                    app.env.pop('MONEYHUB_PASSWORD')
                    app.env['MONEYHUB_PIN'] = '4242'
                app.start()
                secret = PASSWORD if mode == 'password' else '4242'
                code, headers, raw = app.request('POST', '/api/login', {'password': secret})
                self.assertEqual((code, json.loads(raw)['auth']), (200, mode))
                cookie = headers['set-cookie'].split(';')[0]
                code, _, raw = app.request('POST', '/api/passkeys/register/start', {'label': 'Synthetic key'}, cookie=cookie)
                self.assertEqual((code, json.loads(raw)), (403, {'error': f'enter your {word} again first', 'pin_required': True}))
                code, _, raw = app.request('POST', '/api/passkeys/pin', {'pin': 'not it'}, cookie=cookie)
                self.assertEqual((code, json.loads(raw)['error']), (403, f'wrong {word}'))
                self.assertEqual(app.request('POST', '/api/passkeys/pin', {'pin': secret}, cookie=cookie)[0], 200)
                app.stop()

    # L7
    def test_passkey_sign_in_start_is_rate_limited(self):
        app = self.app()
        app.start()
        codes = [app.request('POST', '/api/passkeys/login/start', {})[0] for _ in range(11)]
        self.assertEqual(codes[:10], [404]*10, 'no passkey registered yet')
        self.assertEqual(codes[10], 429)

    # L8, I2
    def test_https_origin_always_sets_secure_and_hsts(self):
        plain = self.app('plain')
        plain.start()
        code, headers, _ = plain.request('POST', '/api/login', {'password': PASSWORD})
        self.assertNotIn('Secure', headers['set-cookie'])
        self.assertNotIn('strict-transport-security', {k.lower() for k in headers})
        csp = plain.request('GET', '/')[1]['content-security-policy']
        self.assertIn("object-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        plain.stop()
        app = self.app('https')
        app.env.update(MONEYHUB_ORIGIN='https://hub.example.test', MONEYHUB_RP_ID='hub.example.test')
        app.start()
        code, headers, _ = app.request('POST', '/api/login', {'password': PASSWORD})
        self.assertEqual(code, 200)
        self.assertIn('; Secure', headers['set-cookie'])
        self.assertEqual(headers['strict-transport-security'], 'max-age=31536000')
        self.assertEqual(app.request('GET', '/', headers={'Host': 'hub.example.test'})[0], 200)

    def test_a_request_cannot_write_its_own_log_lines(self):
        app = self.app('log')
        app.env['MONEYHUB_LOG'] = '1'
        app.start()
        app.request('GET', '/api/x%0aPlainbook:%20made-up%20line%1b[2J')
        log = self.log(app)
        self.assertNotIn('\x1b', log)
        self.assertFalse([line for line in log.splitlines() if line.startswith('Plainbook: made-up line')])
        self.assertIn('GET /api/home', (app.request('GET', '/api/home'), self.log(app))[1])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    args, rest = parser.parse_known_args()
    identity.BINARY = str(Path(args.binary).resolve())
    program = unittest.main(argv=['native_auth_hardening', *rest], exit=False, verbosity=2)
    raise SystemExit(not program.result.wasSuccessful())
