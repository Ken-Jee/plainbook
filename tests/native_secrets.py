"""Secrets kept in the app, against the native binary: the first-run password and its setup code, the bank key's
recovery code copy locked by the real sync helper (`plainbook sync --watch`) and brought back after a reinstall, and
Face ID sign-in through Chromium's virtual authenticator (sign-in only: it never locks a copy). Synthetic data only.
Usage: PYTHONPATH=. python tests/native_secrets.py path/to/moneyhub"""
import argparse
import base64
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import unittest

import native_identity as identity
from moneyhub_oss.sources import crypto, keycopy, pairing, setup

BINARY = None
PATH = '/api/connections/setup'
CLIENT_ID = '0123456789abcdef01234567'  # synthetic
CODE_RE = re.compile(r'\b([2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4}-[2-9A-HJ-NP-Z]{4})\b')
WRONG_CODE = "That code didn't open your bank key. Check it and try again."
MISSING = 'the bank key is missing: bring back your saved copy first'


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()


def new_code():
    import secrets
    raw = ''.join(secrets.choice(keycopy.CODE_ALPHABET) for _ in range(keycopy.CODE_LEN))
    return '-'.join(raw[i:i + 4] for i in range(0, len(raw), 4))


def fresh(root):
    """An installation with no sign-in in its settings."""
    app = identity.Installation(root, binary=BINARY)
    app.env.pop('MONEYHUB_PASSWORD')
    return app


def wait_for(check, what, log=None, seconds=30):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, f'{what}: {log.read_text() if log else ""}'
        time.sleep(0.2)


def holds(pid, needles):
    """Which of `needles` sit anywhere in this process's readable memory (None when it can't be read)."""
    found = set()
    try:
        maps = Path(f'/proc/{pid}/maps').read_text().splitlines()
        mem = open(f'/proc/{pid}/mem', 'rb', 0)
    except OSError:
        return None
    with mem:
        for line in maps:
            span, perms = line.split()[:2]
            if 'r' not in perms:
                continue
            start, end = (int(x, 16) for x in span.split('-'))
            if end - start > 1 << 30:
                continue
            try:
                mem.seek(start)
                chunk = mem.read(end - start)
            except (OSError, ValueError, OverflowError):
                continue
            found.update(n for n in needles if n in chunk)
    return found


def stop_all(cls):
    """Class cleanup, registered before anything starts so a failed setUpClass can't leave processes behind."""
    try:
        if cls.proc and cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(10)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        if cls.proc:
            cls.log.close()
    finally:
        cls.app.stop()
        cls.tmp.cleanup()


class FirstRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='first-run-')
        self.app = fresh(Path(self.tmp.name))

    def tearDown(self):
        self.app.stop()
        self.tmp.cleanup()

    def setup(self, code, password='synthetic first password'):
        code_, headers, raw = self.app.request('POST', '/api/setup', {'code': code, 'password': password})
        return code_, json.loads(raw) if raw else None, headers.get('set-cookie')

    def printed_code(self):
        wait_for(lambda: CODE_RE.search((self.app.root/'server.log').read_text()), 'no setup code printed', self.app.root/'server.log')
        return CODE_RE.search((self.app.root/'server.log').read_text()).group(1)

    def test_only_the_holder_of_the_setup_code_creates_the_password(self):
        self.app.start()
        code = self.printed_code()
        self.assertEqual(self.app.api('GET', '/api/login'), {'auth': 'setup', 'min_length': 8, 'signed_in': False})
        self.assertEqual(self.app.request('GET', '/api/connections')[0], 401)
        self.assertEqual(self.app.request('POST', '/api/login', {'password': 'anything at all'})[0], 409)
        saved = (self.app.root/'data/setup-code.json').read_text()
        self.assertNotIn(code, saved)
        self.assertNotIn(code.replace('-', ''), saved)
        for wrong in (None, '2222-2222-2222', code[:-1], code + 'X'):
            self.assertEqual(self.setup(wrong), (401, {'error': 'wrong setup code'}, None), wrong)
        self.assertEqual(self.setup(code, 'short')[:2], (400, {'error': 'use at least 8 characters'}))
        status, body, cookie = self.setup(code.lower().replace('-', ' '))
        self.assertEqual((status, body), (200, {'ok': True, 'auth': 'password'}))
        session = cookie.split(';')[0]
        self.assertEqual(self.app.request('GET', '/api/connections', cookie=session)[0], 200)
        self.assertEqual(self.setup(code, 'another password')[:2], (409, {'error': 'a password is set already; sign in'}))
        self.assertFalse((self.app.root/'data/setup-code.json').exists())
        with sqlite3.connect(self.app.root/'data/hub.sqlite') as db:
            stored, = db.execute("SELECT value FROM settings WHERE key='auth.app_password'").fetchone()
        self.assertTrue(stored.startswith('scrypt$') and 'synthetic first password' not in stored)
        self.app.stop(); self.app.start()
        self.assertEqual(self.app.api('GET', '/api/login')['auth'], 'password')
        self.assertEqual(self.app.request('POST', '/api/login', {'password': 'synthetic first password'})[0], 200)
        self.app.stop()
        self.app.env['MONEYHUB_PASSWORD'] = identity.PASSWORD
        self.app.start()
        self.assertEqual(self.app.request('POST', '/api/login', {'password': 'synthetic first password'})[0], 401,
                         'a password in the server settings wins')
        self.app.login()
        cli = subprocess.run([self.app.binary, 'setup-code'], env=self.app.env, capture_output=True, text=True, timeout=30)
        self.assertEqual((cli.returncode, cli.stdout.startswith('STOP:')), (1, True), cli.stdout)

    def test_wrong_codes_are_paced_but_never_lock_the_owner_out_and_the_cli_replaces_the_code(self):
        self.app.env.update(MONEYHUB_TRUSTED_PROXY='1', MONEYHUB_TRUSTED_PROXY_FROM='127.0.0.1/32')
        self.app.start()
        first = self.printed_code()
        cli = subprocess.run([self.app.binary, 'setup-code'], env=self.app.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(cli.returncode, 0, cli.stdout + cli.stderr)
        second = CODE_RE.search(cli.stdout).group(1)
        self.assertEqual(self.setup(first)[0], 401, 'a new code replaces the old one')
        far = {'X-Forwarded-For': '203.0.113.5'}
        wrong = {'code': '2222-2222-2222', 'password': 'synthetic first password'}
        answers = [self.app.request('POST', '/api/setup', wrong, headers=far)[0] for _ in range(11)]
        self.assertEqual(answers, [401] * 10 + [429], 'paced per address')
        self.assertEqual({self.setup('2222-2222-2222')[0] for _ in range(12)}, {401}, 'never paced on this computer')
        self.assertEqual(self.setup(second)[0], 200, 'no lock for the owner')

    def test_a_settings_password_removes_the_app_one_for_good(self):
        self.app.start()
        status, _, cookie = self.setup(self.printed_code())
        self.assertEqual(status, 200)
        self.app.stop()
        self.app.env['MONEYHUB_PASSWORD'] = identity.PASSWORD
        self.app.start()
        self.assertEqual(self.app.request('GET', '/api/connections', cookie=cookie.split(';')[0])[0], 401, 'signed out')
        self.app.stop()
        self.app.env.pop('MONEYHUB_PASSWORD')
        self.app.start()
        self.assertEqual(self.app.api('GET', '/api/login')['auth'], 'setup', 'no quiet fallback to the old password')


class KeyCopies(unittest.TestCase):
    """The real sync helper locks copies and brings the key back after the bank-key folder is lost."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix='key-copies-')
        cls.app = identity.Installation(Path(cls.tmp.name), binary=BINARY)
        cls.proc = None
        cls.addClassCleanup(stop_all, cls)
        cls.server = cls.app.start()
        cls.cookie = cls.app.login()
        cls.helper_env = {k: v for k, v in cls.app.env.items() if k != 'MONEYHUB_PASSWORD'}
        cls.helper_env.update(HOME=cls.tmp.name)
        cls.key_file = Path(cls.tmp.name)/'.config/plainbook/bank.key'
        cls.start_helper()
        got = cls.send('plaid', {'client_id': CLIENT_ID, 'secret': 'synthetic-secret', 'env': 'sandbox'})
        assert got['state'] == 'done', got

    @classmethod
    def start_helper(cls):
        if cls.proc:
            cls.proc.terminate()
            cls.proc.wait(10)
            cls.log.close()
        beat = cls.app.root/'helper/helper.json'
        beat.unlink(missing_ok=True)
        cls.log = open(cls.app.root/'helper.log', 'ab')
        cls.proc = subprocess.Popen([cls.app.binary, 'sync', '--watch'], env=cls.helper_env, stdout=cls.log, stderr=cls.log)
        wait_for(lambda: beat.exists() or cls.proc.poll() is not None, 'the helper did not start', cls.app.root/'helper.log')
        assert cls.proc.poll() is None, (cls.app.root/'helper.log').read_text()

    @classmethod
    def helper(self):
        return self.app.api('GET', '/api/connections', cookie=self.cookie)['helper']

    @classmethod
    def sealed(self, source, plain):
        h = self.helper()
        return setup.seal(h['public_key'], json.dumps({'source': source, 'nonce': h['nonce'], **plain}))

    @classmethod
    def pairing_code(self):
        """What the owner reads in the helper's log (written the way the Rust helper writes it)."""
        return pairing.make_code(Path(self.tmp.name)/'.config/plainbook')

    @classmethod
    def send(self, source, plain, sealed=None):
        sealed = sealed or self.sealed(source, plain)
        rid = self.app.api('POST', PATH, {'source': source, 'sealed': sealed}, cookie=self.cookie, status=202)['id']
        return self.answer(rid)

    @classmethod
    def answer(self, rid):
        deadline = time.monotonic() + 60
        while True:
            got = self.app.api('GET', f'{PATH}?id={rid}', cookie=self.cookie)
            if got['state'] != 'waiting':
                return got
            assert time.monotonic() < deadline, (self.app.root/'helper.log').read_text()
            time.sleep(0.3)

    def reinstall(self):
        """The bank-key folder is lost; the data (connections and the copy) is kept."""
        self.key_file.unlink()
        type(self).start_helper()
        wait_for(lambda: (self.helper()['bank_key'] or {}).get('missing'), 'the helper did not wait for a copy')

    def db(self):
        return sqlite3.connect(self.app.env['MONEYHUB_BANK_DB'])

    def opens(self, code):
        """The bank key, if `code` opens the copy in the bank data (what Python's keycopy reads, too)."""
        db = self.db()
        try:
            got = keycopy.row(db)
        finally:
            db.close()
        return got and keycopy.unwrap(got['blob'], keycopy.secret(code), got['fingerprint'])

    def plant(self, key, code):
        fp = crypto.TokenCipher.fingerprint(key)
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO key_copies(id,kind,fingerprint,blob,created_at) VALUES('code','code',?,?,'x')",
                       (fp, keycopy.wrap(key, keycopy.secret(code), fp)))
        db.close()

    def test_1_a_code_copy_needs_the_pairing_code_and_opens_in_python_too(self):
        key = self.key_file.read_text().strip()
        evil = new_code()
        forged = ({}, {'current': evil}, {'assertion': {}}, {'kind': 'passkey', 'cred': b64(os.urandom(32)), 'salt': b64(os.urandom(32))},
                  {'pairing': '2222-2222-2222'})
        for extra in forged:  # review A, and a sign-in passkey answer replayed into a copy (review finding 1)
            got = self.send('key-copy', {'secret': evil, **extra})
            self.assertEqual(got['state'], 'failed', extra)
        type(self).start_helper()  # the tries above count; start clean
        self.assertIsNone(self.helper()['bank_key']['code_at'])
        type(self).code = new_code()
        self.assertEqual(self.send('key-copy', {'secret': self.code, 'pairing': self.pairing_code()})['state'], 'done')
        bank_key = self.helper()['bank_key']
        self.assertTrue(bank_key['saved'])
        self.assertIsInstance(bank_key['code_at'], str)
        self.assertFalse({'copies', 'paired'} & set(bank_key))
        self.assertEqual(self.opens(self.code), key)
        self.assertFalse(self.opens(evil))
        for secret in (key, self.code, self.code.replace('-', '')):
            self.assertNotIn(secret, json.dumps(self.helper()))
            self.assertNotIn(secret.encode(), Path(self.app.env['MONEYHUB_BANK_DB']).read_bytes())

    def test_2_a_new_code_needs_the_current_one_or_the_pairing_code(self):
        key = self.key_file.read_text().strip()
        evil = new_code()
        self.assertEqual(self.send('key-copy', {'secret': evil})['error'], pairing.NEEDED)
        self.assertEqual(self.send('key-copy', {'secret': evil, 'current': new_code()})['error'], setup.NOT_CURRENT)
        with self.db() as db:  # review finding 2: the bank data doesn't decide whether a code exists
            db.execute('DELETE FROM key_copies')
        self.assertEqual(self.send('key-copy', {'secret': evil})['error'], pairing.NEEDED)
        type(self).start_helper()
        self.plant(key, evil)
        self.assertEqual(self.send('key-copy', {'secret': new_code(), 'current': evil})['error'], setup.NOT_CURRENT)
        self.assertIsNone(self.helper()['bank_key']['code_at'], 'a planted row is not listed')
        type(self).start_helper()
        self.assertEqual(self.send('key-copy', {'secret': self.code, 'pairing': self.pairing_code()})['state'], 'done',
                         'a lost code: the pairing code')
        newer = new_code()
        self.assertEqual(self.send('key-copy', {'secret': newer, 'current': self.code})['state'], 'done')
        type(self).code = newer
        self.assertEqual(self.opens(newer), key)
        with self.db() as db:  # an earlier build's Face ID copy is deleted when the helper starts
            db.execute("INSERT INTO key_copies(id,kind,fingerprint,blob,created_at) VALUES('pk-00000000000000aa','passkey','x','{}','x')")
        type(self).start_helper()
        with self.db() as db:
            self.assertEqual(db.execute('SELECT id, kind FROM key_copies').fetchall(), [('code', 'code')])

    def test_3_the_web_server_only_relays_sealed_requests_and_never_holds_the_key(self):
        st, _, raw = self.app.request('POST', PATH, {'source': 'key-copy', 'plain': {'secret': new_code()}}, cookie=self.cookie)
        self.assertEqual((st, json.loads(raw)), (400, {'error': 'your browser must lock this itself; open Plainbook over https'}))
        key = self.key_file.read_text().strip()
        found = holds(self.server.pid, [key.encode(), self.code.encode(), self.code.replace('-', '').encode()])
        if found is None:
            self.skipTest('this host does not let the test read the server process memory')
        self.assertEqual(found, set(), 'the web server process never held the bank key or the code')

    def test_4_after_a_reinstall_the_code_alone_brings_the_key_back(self):
        key = self.key_file.read_text()
        self.reinstall()
        bank_key = self.helper()['bank_key']
        self.assertEqual(bank_key['fingerprint'], None)
        self.assertIsInstance(bank_key['code_at'], str)
        self.assertEqual(self.send('plaid', {'client_id': CLIENT_ID, 'secret': 'x', 'env': 'sandbox', 'current': 'synthetic-secret'})['error'], MISSING)
        sealed = self.sealed('key-restore', {'secret': new_code()})
        ids = [self.app.api('POST', PATH, {'source': 'key-restore', 'sealed': sealed}, cookie=self.cookie, status=202)['id'] for _ in range(2)]
        answers = sorted((a['state'], a['error']) for a in map(self.answer, ids))
        self.assertEqual(answers, [('failed', WRONG_CODE), ('failed', setup.STALE)], 'a replayed request is refused')
        self.assertEqual(self.send('key-restore', {'secret': self.code})['state'], 'done')
        self.assertEqual(self.key_file.read_text(), key)
        self.assertEqual(self.key_file.stat().st_mode & 0o777, 0o600)
        wait_for(lambda: not self.helper()['bank_key']['missing'], 'the helper did not pick the key back up')
        self.assertEqual(self.helper()['bank_key']['fingerprint'], crypto.TokenCipher.fingerprint(key.strip()))

    def test_5_wrong_tries_are_limited_and_count_as_in_python(self):
        key = self.key_file.read_text()
        self.reinstall()
        self.assertEqual(self.send('key-copy', {'secret': new_code()})['error'], MISSING)
        for _ in range(setup.RESTORE_TRIES - 1):
            self.assertEqual(self.send('key-restore', {'secret': new_code()})['error'], WRONG_CODE)
        got = self.send('key-restore', {'secret': self.code})
        self.assertEqual(got['error'], 'Too many tries. Wait 15 minutes, then try again.')
        self.assertFalse(self.key_file.exists())
        type(self).start_helper()
        self.assertEqual(self.send('key-restore', {'secret': self.code})['state'], 'done')
        self.assertEqual(self.key_file.read_text(), key)

    def test_6_review_B_a_planted_key_is_never_adopted(self):
        real = self.key_file.read_text().strip()
        self.reinstall()
        evil_key, evil_code = crypto.TokenCipher.generate_key(), new_code()
        db = self.db()
        with db:
            got = keycopy.row(db)
        db.close()
        self.plant(evil_key, evil_code)
        with self.db() as db:
            db.execute("INSERT INTO source_settings(id,kind,secret,updated_at) VALUES('!a','x',?,'x')",
                       (crypto.TokenCipher(evil_key).encrypt('{}'),))
        got_evil = self.send('key-restore', {'secret': evil_code})
        self.assertEqual(got_evil['error'], "That copy isn't of the bank key this sync helper had. Nothing was changed.")
        self.assertFalse(self.key_file.exists())
        with self.db() as db:
            db.execute("UPDATE key_copies SET fingerprint=?, blob=? WHERE id='code'", (got['fingerprint'], got['blob']))
        self.assertEqual(self.send('key-restore', {'secret': self.code})['state'], 'done')
        self.assertEqual(self.key_file.read_text().strip(), real)
        self.assertIn(f'fingerprint {crypto.TokenCipher.fingerprint(real)}', (self.app.root/'helper.log').read_text())


class FaceId(unittest.TestCase):
    """In Chromium with a virtual authenticator: create the password on the first visit, turn on Face ID, and sign in
    with it. Face ID only signs in: the bank key's Save-a-copy sheet offers a recovery code and nothing else."""

    @classmethod
    def setUpClass(cls):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as p:
                p.chromium.launch(headless=True).close()
        except Exception as e:
            raise unittest.SkipTest(f'Playwright Chromium not available ({e})')
        cls.tmp = tempfile.TemporaryDirectory(prefix='face-id-')
        cls.app = fresh(Path(cls.tmp.name))
        cls.proc = None
        cls.addClassCleanup(stop_all, cls)
        cls.app.start()
        cls.helper_env = dict(cls.app.env, HOME=cls.tmp.name)
        KeyCopies.start_helper.__func__(cls)

    def test_face_id_signs_in_and_never_offers_to_lock_a_copy(self):
        from playwright.sync_api import sync_playwright
        code = FirstRun.printed_code(self)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={'width': 390, 'height': 844}, device_scale_factor=2, is_mobile=True, has_touch=True)
            page = ctx.new_page()
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            cdp = ctx.new_cdp_session(page)
            cdp.send('WebAuthn.enable')
            cdp.send('WebAuthn.addVirtualAuthenticator', {'options': {
                'protocol': 'ctap2', 'ctap2Version': 'ctap2_1', 'transport': 'internal', 'hasResidentKey': True,
                'hasUserVerification': True, 'isUserVerified': True, 'automaticPresenceSimulation': True}})
            page.goto(self.app.base + '/'); page.wait_for_selector('#first-run')
            page.fill('#fr-code', code); page.fill('#fr-pw', 'synthetic first password'); page.click('#first-run [type=submit]')
            page.wait_for_selector('#pk-on', timeout=30000); page.click('#pk-on')
            page.wait_for_selector('#tabs', state='visible', timeout=30000)
            ctx.clear_cookies()
            page.goto(self.app.base + '/'); page.wait_for_selector('#pk-in', timeout=15000)
            page.click('#pk-in'); page.wait_for_selector('#tabs', state='visible', timeout=15000)
            page.goto(self.app.base + '/#/connections'); page.wait_for_selector('.card.bank-key', timeout=30000)
            page.click('.card.bank-key'); page.wait_for_selector('#bk-code')
            sheet = page.inner_text('#sheet-root')
            self.assertNotIn('Face ID', sheet)
            self.assertNotIn('passkey', sheet.lower())
            self.assertEqual(errors, [])
            browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    args, rest = parser.parse_known_args()
    BINARY = str(Path(args.binary).resolve())
    identity.BINARY = BINARY
    program = unittest.main(argv=['native_secrets', *rest], exit=False)
    raise SystemExit(not program.result.wasSuccessful())
