import argparse
from contextlib import closing
import base64
import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import time
import unittest

BINARY = None
BASELINE = None
PASSWORD = 'synthetic owner password'


def baseline_binary(baseline):
    # A historical executable is still accepted for direct comparisons.
    return BINARY if Path(baseline).suffix == ".sql" else baseline


def prepare_upgrade(app, baseline):
    app.stop()
    app.binary = BINARY
    if Path(baseline).suffix != ".sql":
        return
    snapshot = Path(baseline).read_bytes()
    if hashlib.sha256(snapshot).hexdigest() != "41959c47ad17222b3ac5e00f7dad2496b88e91bfc50ee0a6e602877da564b27d":
        raise ValueError("Unexpected migration baseline")
    # Recreate both old databases. Only the test's fresh grants and virtual authenticator
    # travel back to the old schema. No real credentials or browser keys live in the fixture.
    data = app.root / "data"
    seed = data.rename(app.root / "seed")
    data.mkdir(mode=0o700)
    (seed / "session.key").rename(data / "session.key")
    hub, keys = snapshot.decode().split("-- passkeys.sqlite")
    for name, schema, tables in [("hub.sqlite", hub, ("agent_tokens", "device_tokens")),
                                 ("passkeys.sqlite", keys, ("passkeys",))]:
        with closing(sqlite3.connect(data / name)) as db:
            db.executescript(schema)
            db.execute("ATTACH DATABASE ? AS seed", (str(seed / name),))
            for table in tables:
                columns = ",".join(row[1] for row in db.execute(f"PRAGMA main.table_info({table})"))
                db.execute(f"INSERT INTO main.{table} SELECT {columns} FROM seed.{table}")
            if name == "passkeys.sqlite":
                db.execute("INSERT INTO main.meta SELECT * FROM seed.meta WHERE key='user_id'")
            db.commit()


def register_virtual(page):
    page.evaluate('''async ({password}) => {
        const post=async(p,b)=>{let r=await (window.mhSessionFetch || window.fetch.bind(window))(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});if(!r.ok)throw Error(p+':'+r.status);return r.json()};
        await post('/api/login',{password});await post('/api/passkeys/pin',{pin:password});
        let opts=await post('/api/passkeys/register/start',{label:'Synthetic virtual key'});
        let dec=s=>Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
        let enc=b=>btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
        let p=opts.publicKey;p.challenge=dec(p.challenge);p.user.id=dec(p.user.id);p.excludeCredentials=(p.excludeCredentials||[]).map(x=>({...x,id:dec(x.id)}));
        let cred=await navigator.credentials.create({publicKey:p});
        await post('/api/passkeys/register/finish',{id:opts.id,credential:{id:cred.id,rawId:enc(cred.rawId),type:cred.type,response:{attestationObject:enc(cred.response.attestationObject),clientDataJSON:enc(cred.response.clientDataJSON)}}});
    }''',{'password':PASSWORD})


class Installation:
    def __init__(self, root, binary=None, no_auth=False, command='serve'):
        self.root = root
        self.binary = binary or BINARY
        self.command = command
        self.procs = []
        self.env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
        self.env.update(MONEYHUB_DATA_DIR=str(root/'data'), MONEYHUB_BANK_DB=str(root/'bank.sqlite'),
                        MONEYHUB_PASSWORD=PASSWORD, MONEYHUB_NOTIFIER='none', MONEYHUB_TODAY='2030-06-15',
                        MONEYHUB_RECEIPTS='1', MONEYHUB_RECEIPTS_MIN_FREE_MB='0', MONEYHUB_AGENT_RATE='10000',
                        MONEYHUB_HELPER_DIR=str(root/'helper'))
        if no_auth:
            self.env['MONEYHUB_NO_AUTH'] = '1'
        subprocess.run([self.binary, 'fixture', self.env['MONEYHUB_BANK_DB'], '--as-of', '2030-06-15'], env=self.env, check=True, stdout=subprocess.DEVNULL)
        self.port = self.free_port()
        self.base = f'http://localhost:{self.port}'
        self.env.update(MONEYHUB_RP_ID='localhost', MONEYHUB_ORIGIN=self.base)

    @staticmethod
    def free_port():
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            return sock.getsockname()[1]

    def spawn(self, port=None):
        port = port or self.port
        log = (self.root/'server.log').open('a')
        proc = subprocess.Popen([self.binary, self.command, '--bind', '127.0.0.1', '--port', str(port)], env=self.env, stdout=log, stderr=log)
        log.close()
        self.procs.append(proc)
        return proc

    def start(self, port=None, fail=False):
        proc = self.spawn(port)
        for _ in range(100):
            if proc.poll() is not None:
                if fail:
                    assert proc.returncode != 0
                    return proc
                raise AssertionError((self.root/'server.log').read_text())
            try:
                if self.request('GET', '/api/health', port=port)[0] == 200:
                    assert not fail, 'incomplete identity unexpectedly served HTTP'
                    return proc
            except OSError:
                pass
            time.sleep(.05)
        raise AssertionError('server startup timed out')

    def stop(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
        self.procs.clear()

    def request(self, method, path, body=None, cookie=None, bearer=None, port=None, headers=None):
        h = {'Origin': self.base, 'Host': 'localhost:'+str(port or self.port), 'Content-Type': 'application/json'}
        if cookie:
            h['Cookie'] = cookie
        if bearer:
            h['Authorization'] = 'Bearer '+bearer
        h.update(headers or {})
        supplied = {key.lower() for key in h}
        session_cookie = next((value for key, value in h.items() if key.lower() == 'cookie'), None)
        public_posts = ('/api/login', '/api/passkeys/login/start', '/api/passkeys/login/finish')
        if (session_cookie and 'authorization' not in supplied and 'x-csrf-token' not in supplied
                and method.upper() in ('POST', 'PUT', 'PATCH', 'DELETE')
                and path.split('?', 1)[0] not in public_posts):
            code, _, raw = self.request('GET', '/api/session', cookie=session_cookie, port=port)
            if code == 200:
                session = json.loads(raw)
                if session.get('csrf_required') and session.get('csrf_token'):
                    h['X-CSRF-Token'] = session['csrf_token']
        data = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else None
        connection = http.client.HTTPConnection('127.0.0.1', port or self.port, timeout=10)
        connection.request(method, path, data, h)
        response = connection.getresponse()
        result = (response.status, dict(response.getheaders()), response.read())
        connection.close()
        return result

    def api(self, method, path, body=None, status=200, **kw):
        code, headers, raw = self.request(method, path, body, **kw)
        assert code == status, (method, path, code, raw[:300])
        return json.loads(raw) if raw else None

    def login(self, **kw):
        code, headers, raw = self.request('POST', '/api/login', {'password': PASSWORD}, **kw)
        assert code == 200, (code, raw)
        cookie = headers['set-cookie'].split(';')[0]
        assert 'HttpOnly' in headers['set-cookie'] and 'SameSite=Lax' in headers['set-cookie']
        return cookie

    def sql(self, sql, args=(), passkeys=False):
        with sqlite3.connect(self.root/'data'/('passkeys.sqlite' if passkeys else 'hub.sqlite')) as c:
            return c.execute(sql, args).fetchall()

    def cli(self, *args):
        result = subprocess.run([self.binary, *map(str, args)], env=self.env,
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, (args, result.returncode, result.stdout, result.stderr)
        return result.stdout

    def grant(self, cookie):
        return self.api('POST', '/api/agents/tokens', {'label': 'Synthetic scoped reader', 'scopes': [{'data_type':'accounts','mode':'read'}]}, cookie=cookie, status=201)['token']

    def receipt(self, cookie):
        return self.api('POST', '/api/receipts/tokens', {'label':'Synthetic upload'}, cookie=cookie, status=201)['token']


class IdentityContracts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='owner-identity-')
        self.root = Path(self.tmp.name)
        self.installations = []

    def tearDown(self):
        for app in self.installations:
            app.stop()
        self.tmp.cleanup()

    def app(self, name='a', **kw):
        p = self.root/name
        p.mkdir()
        app = Installation(p, **kw)
        self.installations.append(app)
        return app

    def test_logout_replay(self):
        app = self.app()
        app.start()
        cookie = app.login()
        app.api('GET', '/api/accounts', cookie=cookie)
        port2 = app.free_port()
        app.start(port2)
        app.api('GET', '/api/accounts', cookie=cookie, port=port2)
        app.api('POST', '/api/logout', {}, cookie=cookie)
        app.api('GET', '/api/accounts', cookie=cookie, status=401)
        app.api('GET', '/api/accounts', cookie=cookie, port=port2, status=401)
        app.stop()
        app.start()
        app.api('GET', '/api/accounts', cookie=cookie, status=401)
        fresh = app.login()
        app.api('GET', '/api/accounts', cookie=fresh)

    def test_backup_restore_recovery(self):
        original = self.app('original')
        original.start()
        cookie = original.login()
        owner = original.api('GET', '/api/me', cookie=cookie)
        accounts = original.api('GET', '/api/accounts', cookie=cookie)['accounts']
        original.stop()
        original.cli('backup')
        archive = next((original.root/'data/backups').glob('*.tar.gz'))
        restored = self.app('restored')
        Path(restored.env['MONEYHUB_BANK_DB']).unlink()
        restored.cli('restore', archive)
        restored.start()
        cookie = restored.login()
        self.assertEqual(restored.api('GET', '/api/me', cookie=cookie), owner)
        self.assertEqual(restored.api('GET', '/api/accounts', cookie=cookie)['accounts'], accounts)
        restored.stop()
        restored.cli('classify')
        restored.start()
        restored.api('GET', '/api/accounts', cookie=restored.login())

    def test_preupgrade_backup_restore(self):
        app = self.app(binary=baseline_binary(BASELINE))
        app.start()
        prepare_upgrade(app, BASELINE)
        app.cli('migrate')
        archive = next((app.root/'data/backups').glob('*.tar.gz'))
        app.start()
        later_cookie = app.login()
        accounts = app.api('GET', '/api/accounts', cookie=later_cookie)['accounts']
        app.stop()
        app.cli('restore', '--force', archive)
        app.start()
        app.api('GET', '/api/accounts', cookie=later_cookie, status=401)
        cookie = app.login()
        self.assertEqual(app.api('GET', '/api/accounts', cookie=cookie)['accounts'], accounts)
        owner = app.api('GET', '/api/me', cookie=cookie)
        app.stop()
        app.cli('classify')
        app.start()
        self.assertEqual(app.api('GET', '/api/me', cookie=app.login()), owner)
        self.assertEqual(app.sql('SELECT count(*) FROM access_actors'), [(1,)])
        self.assertEqual(app.sql('SELECT count(*) FROM access_memberships'), [(1,)])

    def test_demo_restarts_with_fresh_identity(self):
        from playwright.sync_api import sync_playwright
        app = self.app(command='demo')
        app.start()
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context()
            page = context.new_page()
            page.goto(app.base)
            cdp = context.new_cdp_session(page)
            cdp.send('WebAuthn.enable')
            cdp.send('WebAuthn.addVirtualAuthenticator', {'options': {'protocol':'ctap2', 'transport':'internal', 'hasResidentKey':True, 'hasUserVerification':True, 'isUserVerified':True, 'automaticPresenceSimulation':True}})
            register_virtual(page)
            cookie = 'mh_session='+next(c['value'] for c in context.cookies() if c['name']=='mh_session')
            owner = app.api('GET', '/api/me', cookie=cookie)
            self.assertEqual(len(app.api('GET', '/api/passkeys', cookie=cookie)['items']), 1)
            app.stop()
            app.start()
            app.api('GET', '/api/accounts', cookie=cookie, status=401)
            fresh = app.login()
            self.assertNotEqual(app.api('GET', '/api/me', cookie=fresh)['instance_id'], owner['instance_id'])
            self.assertEqual(app.api('GET', '/api/passkeys', cookie=fresh)['items'], [])
            browser.close()

    def test_session_identity_expiry_and_legacy(self):
        app = self.app()
        app.start()
        cookie = app.login()
        me = app.api('GET', '/api/me', cookie=cookie)
        self.assertEqual((me['role'], me['sharing_enabled']), ('owner', False))
        raw = cookie.split('=', 1)[1]
        rows = app.sql('SELECT token_hash,actor_id,membership_id FROM access_sessions')
        self.assertEqual(rows, [(hashlib.sha256(raw.encode()).hexdigest(), me['actor_id'], me['membership_id'])])
        self.assertNotIn(raw, (app.root/'data/hub.sqlite').read_bytes().decode(errors='ignore'))
        app.api('GET', '/api/accounts', cookie=cookie[:-1]+('0' if cookie[-1]!='0' else '1'), status=401)
        key = (app.root/'data/session.key').read_bytes()
        msg = str(int(time.time()))+'.abcdef0123456789'
        legacy = msg+'.'+hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()
        app.api('GET', '/api/accounts', cookie='mh_session='+legacy, status=401)
        app.sql('UPDATE access_sessions SET expires_at=0')
        app.api('GET', '/api/accounts', cookie=cookie, status=401)
        app.stop()
        app.start()
        app.api('GET', '/api/accounts', cookie=cookie, status=401)
        app.api('POST', '/api/household/invites', {}, cookie=app.login(), status=404)

    def test_cross_installation_and_grants(self):
        a, b = self.app('a'), self.app('b')
        a.start(); b.start()
        ca, cb = a.login(), b.login()
        ma, mb = a.api('GET', '/api/me', cookie=ca), b.api('GET', '/api/me', cookie=cb)
        self.assertNotEqual(ma['instance_id'], mb['instance_id'])
        self.assertEqual(a.api('GET','/api/accounts',cookie=ca)['accounts'][0]['account_id'], b.api('GET','/api/accounts',cookie=cb)['accounts'][0]['account_id'])
        b.api('GET', '/api/accounts', cookie=ca, status=401)
        token, receipt = a.grant(ca), a.receipt(ca)
        a.api('GET','/api/agent/v1/tools',bearer=token)
        b.api('GET','/api/agent/v1/tools',bearer=token,status=401)
        a.api('GET','/api/accounts',bearer=token,status=401)
        a.api('POST','/api/agent/v1/call/set_view',{},bearer=token,status=403)
        b.api('POST','/api/receipts/upload',{},bearer=receipt,status=401)
        self.assertEqual(a.request('POST','/api/receipts/upload',{},bearer=receipt)[0],415)
        self.assertEqual(a.request('POST','/api/receipts/upload',{},cookie=ca)[0],415)
        png=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jF1kAAAAASUVORK5CYII=')
        for authority in ({'cookie':ca},{'bearer':receipt}):
            uploaded=a.api('POST','/api/receipts/upload',png,status=201,headers={'Content-Type':'image/png'},**authority)
            self.assertEqual(uploaded['status'],'received')
        logos=a.root/'data/logos';logos.mkdir(exist_ok=True)
        name='a'*16+'.png';(logos/name).write_bytes(png)
        self.assertEqual(a.request('GET','/logos/'+name,cookie=ca)[0],200)
        self.assertEqual(a.request('HEAD','/logos/'+name,cookie=ca)[0],200)
        a.api('POST','/api/logout',{},cookie=ca)
        self.assertEqual(a.request('POST','/api/receipts/upload',{},cookie=ca)[0],401)
        a.api('GET','/logos/synthetic.png',cookie=ca,status=401)
        a.api('GET','/api/agent/v1/tools',bearer=token)
        self.assertEqual(a.request('POST','/api/receipts/upload',{},bearer=receipt)[0],415)

    def test_grant_binding_denials(self):
        app = self.app()
        app.start()
        cookie = app.login()
        agent, receipt = app.grant(cookie), app.receipt(cookie)
        message = {'jsonrpc':'2.0', 'id':1, 'method':'tools/list'}
        for field in ('membership_version', 'instance_id'):
            previous = app.sql('SELECT '+field+" FROM access_grants WHERE kind='agent'")[0][0]
            bad = previous+1 if isinstance(previous, int) else previous+'-unbound'
            proc = subprocess.Popen([BINARY, 'mcp', '--stdio'], env=dict(app.env, MONEYHUB_AGENT_TOKEN=agent),
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            app.procs.append(proc)
            proc.stdin.write(json.dumps(message)+'\n');proc.stdin.flush()
            self.assertIn('tools', json.loads(proc.stdout.readline())['result'])
            app.sql('UPDATE access_grants SET '+field+"=? WHERE kind='agent'", (bad,))
            try:
                app.api('GET', '/api/me', cookie=cookie)
                app.api('GET', '/api/agent/v1/tools', bearer=agent, status=401)
                app.api('POST', '/mcp', message, bearer=agent, status=401)
                self.assertEqual(app.request('POST', '/api/receipts/upload', {}, bearer=receipt)[0], 415)
                proc.stdin.write(json.dumps(dict(message, id=2))+'\n');proc.stdin.flush()
                stdout, stderr = proc.communicate(timeout=10)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(any('tools' in json.loads(line).get('result', {}) for line in stdout.splitlines() if line))
            finally:
                app.sql('UPDATE access_grants SET '+field+"=? WHERE kind='agent'", (previous,))
            app.api('GET', '/api/agent/v1/tools', bearer=agent)
            self.assertIn('tools', app.api('POST', '/mcp', message, bearer=agent)['result'])
            previous = app.sql('SELECT '+field+" FROM access_grants WHERE kind='receipt'")[0][0]
            bad = previous+1 if isinstance(previous, int) else previous+'-unbound'
            app.sql('UPDATE access_grants SET '+field+"=? WHERE kind='receipt'", (bad,))
            try:
                app.api('GET', '/api/me', cookie=cookie)
                app.api('GET', '/api/agent/v1/tools', bearer=agent)
                self.assertEqual(app.request('POST', '/api/receipts/upload', {}, bearer=receipt)[0], 401)
            finally:
                app.sql('UPDATE access_grants SET '+field+"=? WHERE kind='receipt'", (previous,))
            self.assertEqual(app.request('POST', '/api/receipts/upload', {}, bearer=receipt)[0], 415)

    def test_owner_modes_and_disabled_sharing(self):
        salt=b'synthetic-salt!!x'
        digest=hashlib.scrypt(PASSWORD.encode(),salt=salt,n=16384,r=8,p=1,dklen=32)
        verifier='scrypt$16384$8$1$'+base64.b64encode(salt).decode()+'$'+base64.b64encode(digest).decode()
        for mode, config in [('hash',{'MONEYHUB_PASSWORD_HASH':verifier,'MONEYHUB_PASSWORD':'ignored synthetic password'}),('pin',{'MONEYHUB_PIN':'4242'}),('password',{}),('off',{'MONEYHUB_NO_AUTH':'1'})]:
            app = self.app(mode)
            app.env.update(config)
            if mode == 'pin': app.env.pop('MONEYHUB_PASSWORD')
            app.start()
            if mode == 'pin':
                code, headers, _ = app.request('POST','/api/login',{'pin':'4242'})
                self.assertEqual(code,200)
                cookie=headers['set-cookie'].split(';')[0]
            else: cookie=app.login()
            app.api('GET','/api/accounts',cookie=cookie)
            app.api('POST','/api/household/invites',{},cookie=cookie,status=404)
            app.api('GET','/api/household/members',cookie=cookie,status=404)
            if mode=='off':
                app.sql('UPDATE access_installation SET ready=0')
                app.api('GET','/api/accounts',status=401)
                app.api('POST','/api/household/invites',{},status=401)
            app.stop()
            before=app.sql('SELECT instance_id,household_id,actor_id,membership_id FROM access_installation')
            app.start()
            self.assertEqual(before,app.sql('SELECT instance_id,household_id,actor_id,membership_id FROM access_installation'))

    def test_incomplete_stores_fail_closed_and_restart(self):
        app=self.app();app.start();cookie=app.login();token=app.grant(cookie);receipt=app.receipt(cookie)
        for store, sql, restore in [(False,'UPDATE access_installation SET ready=0','UPDATE access_installation SET ready=1'),(True,"UPDATE meta SET value='0' WHERE key='owner_ready'","UPDATE meta SET value='1' WHERE key='owner_ready'")]:
            app.sql(sql,passkeys=store)
            app.api('GET','/api/accounts',cookie=cookie,status=401)
            app.api('GET','/api/accounts',status=401)
            app.api('GET','/api/agent/v1/tools',bearer=token,status=401)
            self.assertEqual(app.request('POST','/api/receipts/upload',{},bearer=receipt)[0],401)
            self.assertEqual(app.request('POST','/api/login',{'password':PASSWORD})[0],500)
            app.stop();app.start()
            app.api('GET','/api/accounts',cookie=cookie)
        owner = app.api('GET', '/api/me', cookie=cookie)
        self.assertEqual(app.sql('SELECT count(*) FROM passkeys', passkeys=True), [(0,)])
        for damage in ("UPDATE meta SET value='other-installation' WHERE key='owner_binding'",
                       "DELETE FROM meta WHERE key='owner_binding'"):
            app.sql(damage, passkeys=True)
            app.api('GET', '/api/accounts', cookie=cookie, status=401)
            app.stop()
            app.start()
            cookie = app.login()
            self.assertEqual(app.api('GET', '/api/me', cookie=cookie), owner)

    def test_interrupted_dual_store_migration(self):
        if not BASELINE:
            raise RuntimeError('--baseline is required for actual interrupted migration proof')
        for stage in ('hub-first', 'passkey-first'):
            app=self.app(stage,binary=baseline_binary(BASELINE));app.start();prepare_upgrade(app, BASELINE)
            passkey_lock=sqlite3.connect(app.root/'data/passkeys.sqlite',timeout=2)
            hub_lock=sqlite3.connect(app.root/'data/hub.sqlite',timeout=2)
            try:
                passkey_lock.execute('BEGIN IMMEDIATE')
                proc=app.spawn()
                deadline=time.monotonic()+15
                while time.monotonic()<deadline:
                    try:
                        identity=app.sql('SELECT instance_id,ready FROM access_installation')
                        if identity: break
                    except sqlite3.OperationalError: pass
                    time.sleep(.01)
                else: self.fail('hub preparation did not commit before passkey migration')
                self.assertEqual(identity[0][1],0)
                if stage=='passkey-first':
                    hub_lock.execute('BEGIN IMMEDIATE')
                    passkey_lock.rollback()
                    deadline=time.monotonic()+4
                    while time.monotonic()<deadline:
                        rows=app.sql("SELECT value FROM meta WHERE key='owner_ready'",passkeys=True)
                        if rows==[('1',)]: break
                        time.sleep(.01)
                    else: self.fail('passkey preparation did not commit before hub readiness')
                self.assertIsNone(proc.poll())
                proc.kill();proc.wait(timeout=10)
            finally:
                passkey_lock.close();hub_lock.close()
            app.start()
            cookie=app.login();me=app.api('GET','/api/me',cookie=cookie)
            self.assertEqual(me['instance_id'],identity[0][0])
            self.assertEqual(app.sql('SELECT count(*) FROM access_actors'),[(1,)])
            self.assertEqual(app.sql('SELECT count(*) FROM access_memberships'),[(1,)])
            app.stop()

    def test_stdio_rechecks_persisted_owner(self):
        app=self.app();app.start();cookie=app.login();token=app.grant(cookie)
        env=dict(app.env,MONEYHUB_AGENT_TOKEN=token)
        proc=subprocess.Popen([BINARY,'mcp','--stdio'],env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        app.procs.append(proc)
        def call(i):
            proc.stdin.write(json.dumps({'jsonrpc':'2.0','id':i,'method':'tools/list'})+'\n');proc.stdin.flush()
            return json.loads(proc.stdout.readline())
        self.assertIn('tools',call(1)['result'])
        app.sql('UPDATE access_memberships SET revoked_at=1')
        proc.stdin.write(json.dumps({'jsonrpc':'2.0','id':2,'method':'tools/list'})+'\n');proc.stdin.flush()
        stdout,stderr=proc.communicate(timeout=10)
        self.assertNotEqual(proc.returncode,0)
        self.assertNotIn('"tools":',stdout)

    def test_virtual_passkey_migrates_and_survives_restart(self):
        from playwright.sync_api import sync_playwright
        app=self.app(binary=baseline_binary(BASELINE));app.start()
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            context=browser.new_context();page=context.new_page();page.goto(app.base)
            cdp=context.new_cdp_session(page);cdp.send('WebAuthn.enable')
            cdp.send('WebAuthn.addVirtualAuthenticator',{'options':{'protocol':'ctap2','transport':'internal','hasResidentKey':True,'hasUserVerification':True,'isUserVerified':True,'automaticPresenceSimulation':True}})
            register_virtual(page)
            old_cookie=app.login()
            old_agent,old_receipt=app.grant(old_cookie),app.receipt(old_cookie)
            uid=app.sql("SELECT value FROM meta WHERE key='user_id'",passkeys=True)
            credentials=app.sql('SELECT credential_id,public_key FROM passkeys',passkeys=True)
            prepare_upgrade(app, BASELINE)
            app.cli('migrate')
            preupgrade = next((app.root/'data/backups').glob('*.tar.gz'))
            app.start()
            self.assertEqual(uid,app.sql("SELECT value FROM meta WHERE key='user_id'",passkeys=True))
            self.assertEqual(credentials,app.sql('SELECT credential_id,public_key FROM passkeys',passkeys=True))
            app.api('GET','/api/agent/v1/tools',bearer=old_agent)
            self.assertEqual(app.request('POST','/api/receipts/upload',{},bearer=old_receipt)[0],415)
            app.api('GET','/api/accounts',cookie=old_cookie,status=401)
            context.clear_cookies()
            def sign_in():
                page.evaluate('''async () => {
                    const post=async(p,b)=>{let r=await fetch(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});if(!r.ok)throw Error(p+':'+r.status);return r.json()};
                    let dec=s=>Uint8Array.from(atob(s.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));
                    let enc=b=>btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\\+/g,'-').replace(/\\//g,'_').replace(/=+$/,'');
                    let opts=await post('/api/passkeys/login/start',{});let p=opts.publicKey;p.challenge=dec(p.challenge);p.allowCredentials=p.allowCredentials.map(x=>({...x,id:dec(x.id)}));
                    let cred=await navigator.credentials.get({publicKey:p});
                    await post('/api/passkeys/login/finish',{id:opts.id,credential:{id:cred.id,rawId:enc(cred.rawId),type:cred.type,response:{authenticatorData:enc(cred.response.authenticatorData),clientDataJSON:enc(cred.response.clientDataJSON),signature:enc(cred.response.signature),userHandle:cred.response.userHandle?enc(cred.response.userHandle):null}}});
                }''')
            sign_in()
            cookie='mh_session='+next(c['value'] for c in context.cookies() if c['name']=='mh_session')
            me=app.api('GET','/api/me',cookie=cookie)
            self.assertEqual(app.sql('SELECT actor_id FROM passkey_owners',passkeys=True),[(me['actor_id'],)])
            app.stop();app.start();app.api('GET','/api/accounts',cookie=cookie)
            context.clear_cookies();sign_in()
            app.stop()
            paired = self.root/'paired-backups'
            app.cli('backup', '--out', paired)
            restored = self.app('restored-passkeys')
            Path(restored.env['MONEYHUB_BANK_DB']).unlink()
            restored.cli('restore', next(paired.glob('*.tar.gz')))
            restored.start()
            page.goto(restored.base)
            context.clear_cookies();sign_in()
            cookie = 'mh_session='+next(c['value'] for c in context.cookies() if c['name']=='mh_session')
            self.assertEqual(restored.api('GET', '/api/me', cookie=cookie), me)
            self.assertEqual(restored.sql("SELECT value FROM meta WHERE key='user_id'", passkeys=True), uid)
            self.assertEqual(restored.sql('SELECT credential_id,public_key FROM passkeys', passkeys=True), credentials)
            saved_binding = restored.sql("SELECT value FROM meta WHERE key='owner_binding'", passkeys=True)[0][0]
            for damage in ("UPDATE meta SET value='other-installation' WHERE key='owner_binding'",
                           "DELETE FROM meta WHERE key='owner_binding'"):
                restored.sql(damage, passkeys=True)
                restored.api('GET', '/api/accounts', cookie=cookie, status=401)
                restored.stop();restored.start(fail=True)
                restored.sql("INSERT INTO meta VALUES('owner_binding',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (saved_binding,), passkeys=True)
                restored.start()
                context.clear_cookies();sign_in()
                cookie = 'mh_session='+next(c['value'] for c in context.cookies() if c['name']=='mh_session')
                restored.api('GET', '/api/accounts', cookie=cookie)
            restored.stop()
            app.cli('restore', '--force', preupgrade)
            app.start()
            page.goto(app.base)
            context.clear_cookies();sign_in()
            cookie = 'mh_session='+next(c['value'] for c in context.cookies() if c['name']=='mh_session')
            current = app.api('GET', '/api/me', cookie=cookie)
            self.assertEqual(app.sql('SELECT actor_id FROM passkey_owners', passkeys=True), [(current['actor_id'],)])
            self.assertEqual(app.sql("SELECT value FROM meta WHERE key='user_id'", passkeys=True), uid)
            self.assertEqual(app.sql('SELECT credential_id,public_key FROM passkeys', passkeys=True), credentials)
            app.api('GET', '/api/agent/v1/tools', bearer=old_agent)
            self.assertEqual(app.request('POST', '/api/receipts/upload', {}, bearer=old_receipt)[0], 415)
            browser.close()


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('binary');p.add_argument('--baseline',required=True);p.add_argument('--case');a=p.parse_args()
    BINARY=str(Path(a.binary).resolve());BASELINE=a.baseline
    suite=unittest.defaultTestLoader.loadTestsFromName('IdentityContracts.'+a.case,__import__(__name__)) if a.case else unittest.defaultTestLoader.loadTestsFromTestCase(IdentityContracts)
    result=unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())
