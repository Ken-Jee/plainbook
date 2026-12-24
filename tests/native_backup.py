import argparse
import fcntl
import hashlib
import io
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest

from native_identity import Installation

BINARY = None


def logical(path):
    with sqlite3.connect('file:'+str(path)+'?mode=ro', uri=True) as c:
        return tuple(c.iterdump())


def tree(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob('*') if p.is_file() and not p.name.endswith(('-wal', '-shm'))}


class Checkpoints(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='native-backup-')
        self.root = Path(self.tmp.name)
        self.app = Installation(self.root, binary=BINARY)
        self.app.env['MONEYHUB_STATEMENTS'] = str(self.root/'external-statements.jsonl')
        Path(self.app.env['MONEYHUB_STATEMENTS']).write_text('{"synthetic":true}\n')
        self.app.start()
        self.cookie = self.app.login()
        self.data = self.root/'data'
        for role in ['intake', 'receipts-inbox', 'receipts', 'logos']:
            (self.data/role).mkdir(exist_ok=True)
            (self.data/role/'synthetic.pending').write_bytes(b'synthetic resumable state')
        (self.data/'receipts-request').write_text('2030-06-15\n')
        self.out = self.root/'archives'

    def tearDown(self):
        self.app.stop()
        self.tmp.cleanup()

    def command(self, *args, env=None, good=True):
        result = subprocess.run([str(BINARY), *map(str,args)], env=env or self.app.env,
                                capture_output=True, text=True, timeout=30)
        if good:
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout+result.stderr)
        return result

    def backup(self, no_files=False):
        self.command('backup', '--out', self.out, *(['--no-files'] if no_files else []))
        return next(self.out.glob('*.tar.gz'))

    def destination(self):
        data = self.root/'restored'
        env = dict(self.app.env, MONEYHUB_DATA_DIR=str(data),
                   MONEYHUB_BANK_DB=str(self.root/'other'/'custom-bank.db'),
                   MONEYHUB_STATEMENTS=str(self.root/'other'/'custom-statements.jsonl'))
        return data, env

    def rewrite(self, archive, mutate):
        with tarfile.open(archive) as src:
            rows = [(m.name,src.extractfile(m).read(),m.type) for m in src]
        rows = mutate(rows)
        target = self.root/'damaged.tar.gz'
        with tarfile.open(target,'w:gz') as dst:
            for name,raw,kind in rows:
                m=tarfile.TarInfo(name);m.size=len(raw);m.type=kind
                if kind == tarfile.SYMTYPE:m.linkname='/tmp/forbidden-synthetic-target'
                dst.addfile(m,io.BytesIO(raw))
        return target

    def test_configured_paths_identity_pending_cents_and_no_financial_side_effects(self):
        bank = Path(self.app.env['MONEYHUB_BANK_DB'])
        before = logical(bank)
        bank_sha = hashlib.sha256(bank.read_bytes()).hexdigest()
        key = (self.data/'session.key').read_bytes()
        accounts = self.app.api('GET','/api/accounts',cookie=self.cookie)
        archive = self.backup()
        self.assertEqual(stat.S_IMODE(archive.stat().st_mode),0o600)
        with tarfile.open(archive) as src:
            manifest=json.load(src.extractfile('manifest.json'))
            self.assertEqual(manifest['checkpoint'],'complete')
            names={r['name'] for r in manifest['files']}
            self.assertTrue({'hub.sqlite','bank.sqlite','passkeys.sqlite','session.key','bill-statements.jsonl',
                             'receipts-request','intake/synthetic.pending','receipts-inbox/synthetic.pending'} <= names)
            self.assertEqual(src.extractfile('session.key').read(),key)
            self.assertEqual(src.extractfile('bill-statements.jsonl').read(),Path(self.app.env['MONEYHUB_STATEMENTS']).read_bytes())
            snapshot=self.root/'bank-snapshot';snapshot.write_bytes(src.extractfile('bank.sqlite').read())
            self.assertEqual(logical(snapshot),before)
        self.assertEqual(logical(bank),before)
        self.assertEqual(hashlib.sha256(bank.read_bytes()).hexdigest(),bank_sha)
        self.assertEqual(accounts,self.app.api('GET','/api/accounts',cookie=self.cookie))
        self.assertEqual(key,(self.data/'session.key').read_bytes())
        self.assertFalse(list(self.out.glob('*.part')))
        self.assertFalse(list(self.out.glob('.backup-*')))

    def test_custom_offline_restore_restart_login_identity_and_private_modes(self):
        archive = self.backup()
        source_hub=logical(self.data/'hub.sqlite');source_passkeys=logical(self.data/'passkeys.sqlite')
        data,env=self.destination()
        self.command('restore',archive,'--dry-run',env=env)
        self.assertFalse(data.exists())
        done = self.command('restore',archive,env=env)
        for warning in ('--reset-access', 'passkeys', 'assistant keys', 'upload keys', 'password'):
            self.assertIn(warning, done.stdout)
        self.assertEqual(logical(data/'hub.sqlite'),source_hub)
        self.assertEqual(logical(data/'passkeys.sqlite'),source_passkeys)
        self.assertEqual(logical(Path(env['MONEYHUB_BANK_DB'])),logical(Path(self.app.env['MONEYHUB_BANK_DB'])))
        self.assertFalse((data/'bank.sqlite').exists())
        self.assertEqual((data/'session.key').read_bytes(),(self.data/'session.key').read_bytes())
        for role in ['intake','receipts-inbox','receipts','logos']:
            self.assertEqual((data/role/'synthetic.pending').read_bytes(),b'synthetic resumable state')
        for p in [data/'hub.sqlite',data/'passkeys.sqlite',data/'session.key',Path(env['MONEYHUB_BANK_DB']),Path(env['MONEYHUB_STATEMENTS'])]:
            self.assertEqual(stat.S_IMODE(p.stat().st_mode),0o600)
        other=Installation.__new__(Installation)
        other.root=self.root;other.binary=BINARY;other.command='serve';other.procs=[];other.env=env
        other.port=Installation.free_port();other.base=f'http://localhost:{other.port}'
        other.env.update(MONEYHUB_ORIGIN=other.base)
        try:
            other.start(); cookie=other.login()
            self.assertEqual(other.api('GET','/api/accounts',cookie=cookie),self.app.api('GET','/api/accounts',cookie=self.cookie))
        finally:other.stop()

    def test_reset_access_closes_restored_credentials_before_restart(self):
        from native_identity import PASSWORD, register_virtual
        from playwright.sync_api import sync_playwright

        app = self.app
        app.stop()
        del app.env['MONEYHUB_PASSWORD']
        app.start()
        code = app.cli("setup-code").split()[2]
        app.api('POST', '/api/setup', {'code': code, 'password': PASSWORD})
        cookie = app.login()
        owner = app.api('GET', '/api/me', cookie=cookie)
        agent, receipt = app.grant(cookie), app.receipt(cookie)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(app.base)
            cdp = page.context.new_cdp_session(page)
            cdp.send('WebAuthn.enable')
            cdp.send('WebAuthn.addVirtualAuthenticator', {'options': {
                'protocol': 'ctap2', 'transport': 'internal', 'hasResidentKey': True,
                'hasUserVerification': True, 'isUserVerified': True, 'automaticPresenceSimulation': True}})
            register_virtual(page)
            browser.close()
        self.assertTrue(app.api('GET', '/api/passkeys/status')['registered'])
        app.api('GET', '/api/agent/v1/tools', bearer=agent)
        self.assertEqual(app.request('POST', '/api/receipts/upload', {}, bearer=receipt)[0], 415)
        app.stop()
        app.sql("INSERT INTO push_subscriptions(endpoint,p256dh,auth,vapid_pub,created_at) VALUES('synthetic','x','y','z','now')")
        archive = self.backup()
        original_key = (self.data/'session.key').read_bytes()
        for table in ('agent_tokens', 'device_tokens', 'passkeys'):
            app.sql(f"UPDATE {table} SET revoked_at='later'", passkeys=table == 'passkeys')
        app.cli('sessions', 'revoke-all')
        app.sql("DELETE FROM settings WHERE key='auth.app_password'")
        app.sql("DELETE FROM push_subscriptions")
        stale_code = app.cli("setup-code").split()[2]
        before = logical(self.data/'hub.sqlite')
        args = ('restore', archive, '--force', '--reset-access')
        self.command(*args, '--dry-run')
        self.command(*args, env=dict(app.env, MONEYHUB_NO_AUTH='1'), good=False)
        self.assertEqual(logical(self.data/'hub.sqlite'), before)
        done = self.command(*args)
        self.assertIn('setup code', done.stdout)
        self.assertFalse((self.data/'setup-code.json').exists())
        self.assertNotEqual(original_key, (self.data/'session.key').read_bytes())
        for table in ('access_sessions', 'agent_tokens', 'device_tokens', 'passkeys'):
            self.assertFalse(app.sql(f'SELECT 1 FROM {table} WHERE revoked_at IS NULL', passkeys=table == 'passkeys'))
        self.assertFalse(app.sql("SELECT 1 FROM push_subscriptions"))
        self.assertFalse(app.sql("SELECT 1 FROM settings WHERE key IN ('auth.credential','auth.app_password','auth.device_epoch')"))
        app.start()
        new_password = 'a different synthetic owner password'
        self.assertNotEqual(app.request('POST', '/api/setup', {'code': stale_code, 'password': new_password})[0], 200)
        code = app.cli("setup-code").split()[2]
        app.api('POST', '/api/setup', {'code': code, 'password': new_password})
        status, headers, _ = app.request('POST', '/api/login', {'password': new_password})
        self.assertEqual(status, 200)
        fresh = headers['set-cookie'].split(';')[0]
        self.assertEqual(app.api('GET', '/api/me', cookie=fresh), owner)
        self.assertNotEqual(app.request('POST', '/api/login', {'password': PASSWORD})[0], 200)
        app.api('GET', '/api/accounts', cookie=cookie, status=401)
        app.api('GET', '/api/agent/v1/tools', bearer=agent, status=401)
        app.api('POST', '/api/receipts/upload', {}, bearer=receipt, status=401)
        self.assertFalse(app.api('GET', '/api/passkeys/status')['registered'])
        self.assertEqual(app.request('POST', '/api/passkeys/login/start', {})[0], 404)

    def test_running_refusal_no_force_dry_run_and_unrelated_wal(self):
        archive=self.backup()
        self.command('restore',archive,'--force',good=False)
        self.app.stop()
        neighbor=self.data/'unrelated.sqlite-wal';neighbor.write_bytes(b'keep neighboring WAL')
        self.command('restore',archive,good=False)
        self.command('restore',archive,'--dry-run')
        self.command('restore',archive,'--force')
        self.assertEqual(neighbor.read_bytes(),b'keep neighboring WAL')
        aside=list(self.data.glob('pre-restore-*'));self.assertEqual(len(aside),1)
        self.assertEqual((aside[0]/'session.key').read_bytes(),(self.data/'session.key').read_bytes())
        self.assertTrue((aside[0]/'bank.sqlite').is_file())
        self.assertFalse((self.data/'restore-journal.json').exists())

    def test_audit_checks_both_sides_of_retention(self):
        from tests.test_scheduler import check_audit_retention
        check_audit_retention(self, self.root, [BINARY])

    def test_headless_schedule_preserves_declared_absence_without_generating_session_key(self):
        data=self.root/'headless'
        env=dict(self.app.env,MONEYHUB_DATA_DIR=str(data))
        bank=Path(env['MONEYHUB_BANK_DB']);before=logical(bank)
        self.command('schedule','--once','--jobs','push,audit',env=env)
        self.assertFalse((data/'session.key').exists())
        before_schedule=(data/'schedule.json').read_bytes()
        made=self.command('schedule','--once','--jobs','backup',env=env)
        row=json.loads(next(line.split(': ',1)[1] for line in made.stdout.splitlines() if line.startswith('backup: ')))
        self.assertEqual(row['checkpoint'],'legacy-incomplete')
        self.assertFalse((data/'session.key').exists())
        self.assertEqual(logical(bank),before)
        archive=next((data/'backups').glob('*.tar.gz'))
        with tarfile.open(archive) as src:
            manifest=json.load(src.extractfile('manifest.json'))
            self.assertEqual(manifest['checkpoint'],'legacy-incomplete')
            self.assertIs(manifest['session_key_present'],False)
            self.assertNotIn('session.key',src.getnames())
            self.assertIn('passkeys.sqlite',src.getnames())
            self.assertEqual(src.extractfile('schedule.json').read(),before_schedule)
        target,destination=self.destination()
        restored=self.command('restore',archive,env=destination)
        self.assertIn('checkpoint=legacy-incomplete',restored.stdout)
        self.assertFalse((target/'session.key').exists())
        self.assertEqual((target/'schedule.json').read_bytes(),before_schedule)
        self.assertEqual(logical(target/'hub.sqlite'),logical(data/'hub.sqlite'))
        self.assertEqual(logical(target/'passkeys.sqlite'),logical(data/'passkeys.sqlite'))

    def test_pending_uploads_belong_to_the_restored_ledger(self):
        from moneyhub_oss.intake import uploads
        from native_file_upload import OFX
        first = uploads.receive(io.BytesIO(OFX), len(OFX), 'early.ofx', None, self.data)
        (uploads.inbox(self.data)/'incomplete.part').write_bytes(b'unfinished')
        archive = self.backup()
        later = uploads.receive(io.BytesIO(OFX), len(OFX), 'late.ofx', None, self.data)
        self.app.stop()
        for target, env in (self.destination(), (self.data, self.app.env)):
            with self.subTest(target=target.name):
                self.command('restore', archive, '--force', env=env)
                self.assertEqual(uploads.pending(target), [first])
                self.assertFalse((uploads.inbox(target)/'incomplete.part').exists())
                if target == self.data:
                    self.assertIn(later, uploads.pending(next(target.glob('pre-restore-*'))))
                result = self.command('schedule', '--once', '--jobs', 'uploads', env=env)
                self.assertIn('"files": 1', result.stdout)
                self.assertEqual(uploads.status(target, first)['status'], 'loaded')
                self.assertIsNone(uploads.status(target, later))
                self.assertFalse(uploads.pending(target))

    def test_restore_of_a_backup_without_a_queue_isolates_later_work(self):
        from moneyhub_oss.intake import uploads
        archive = self.backup()
        later = uploads.receive(io.BytesIO(b'foo'), 3, 'late.csv', None, self.data)
        self.app.stop()
        self.command('restore', archive, '--force')
        self.assertFalse(uploads.pending(self.data))
        self.assertEqual(uploads.pending(next(self.data.glob('pre-restore-*'))), [later])

    def test_reader_rejection_prevents_publication_and_pruning(self):
        archive = self.backup()
        backups = self.data/'backups'
        backups.mkdir(exist_ok=True)
        for day in range(1, 31):
            (backups/f'moneyhub-202001{day:02d}T000000Z.tar.gz').hardlink_to(archive)
        before = set(backups.iterdir())
        (self.data/'intake'/'unsafe\\name').write_bytes(b'unreadable path')
        failure = self.command('schedule', '--once', '--jobs', 'backup', good=False)
        self.assertIn('failed', failure.stdout)
        self.assertEqual(set(backups.iterdir()), before)

    def test_database_only_is_explicit(self):
        archive=self.backup(no_files=True)
        with tarfile.open(archive) as src:
            manifest=json.load(src.extractfile('manifest.json'))
            self.assertEqual(manifest['checkpoint'],'database-only')
            self.assertNotIn('receipts/synthetic.pending',{r['name'] for r in manifest['files']})
            self.assertIn('session.key',{r['name'] for r in manifest['files']})

    def test_corruption_missing_duplicates_traversal_symlink_and_identity_refused_unchanged(self):
        archive=self.backup();data,env=self.destination();data.mkdir()
        (data/'keep').write_bytes(b'unchanged')
        variants = {
            'corrupt':lambda rows:[(n,b'corrupt' if n=='hub.sqlite' else r,t) for n,r,t in rows],
            'missing':lambda rows:[row for row in rows if row[0]!='session.key'],
            'duplicate':lambda rows:rows+[next(row for row in rows if row[0]=='hub.sqlite')],
            'manifest-duplicate':lambda rows:rows+[next(row for row in rows if row[0]=='manifest.json')],
            'traversal':lambda rows:rows+[('../escape',b'bad',tarfile.REGTYPE)],
            'symlink':lambda rows:[(n,r,tarfile.SYMTYPE if n=='session.key' else t) for n,r,t in rows],
        }
        for name,mutate in variants.items():
            with self.subTest(name=name):
                bad=self.rewrite(archive,mutate);before=tree(data)
                self.command('restore',bad,'--force',env=env,good=False)
                self.assertEqual(tree(data),before)
                self.assertFalse(Path(env['MONEYHUB_BANK_DB']).exists())

        def mismatch(rows):
            db=self.root/'wrong-passkeys';db.write_bytes(next(r for n,r,t in rows if n=='passkeys.sqlite'))
            with sqlite3.connect(db) as c:c.execute("UPDATE meta SET value='wrong-installation' WHERE key='owner_binding'")
            c.close()
            raw=db.read_bytes()
            out=[]
            for name,value,kind in rows:
                if name=='passkeys.sqlite':value=raw
                if name=='manifest.json':
                    m=json.loads(value)
                    for entry in m['files']:
                        if entry['name']=='passkeys.sqlite':entry.update(bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
                    value=json.dumps(m).encode()
                out.append((name,value,kind))
            return out
        bad=self.rewrite(archive,mismatch);before=tree(data)
        self.command('restore',bad,'--force',env=env,good=False);self.assertEqual(tree(data),before)

    def test_legacy_missing_identity_and_unknown_schema_cannot_claim_complete_restore(self):
        archive=self.backup();data,env=self.destination()
        def legacy(rows):
            out=[]
            for name,raw,kind in rows:
                if name in ('session.key','passkeys.sqlite'):continue
                if name=='manifest.json':
                    m=json.loads(raw);m.pop('checkpoint',None);m.pop('session_key_present',None)
                    m['files']=[r for r in m['files'] if r['name'] not in ('session.key','passkeys.sqlite')]
                    raw=json.dumps(m).encode()
                out.append((name,raw,kind))
            return out
        self.command('restore',self.rewrite(archive,legacy),env=env,good=False)
        self.assertFalse(data.exists())
        def unknown(rows):
            db=self.root/'unknown-schema';db.write_bytes(next(r for n,r,t in rows if n=='hub.sqlite'))
            with sqlite3.connect(db) as c:c.execute("UPDATE schema_migrations SET name='wrong-family' WHERE version=1")
            c.close()
            raw=db.read_bytes();out=[]
            for name,value,kind in rows:
                if name=='hub.sqlite':value=raw
                if name=='manifest.json':
                    m=json.loads(value)
                    for row in m['files']:
                        if row['name']=='hub.sqlite':row.update(bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
                    value=json.dumps(m).encode()
                out.append((name,value,kind))
            return out
        self.command('restore',self.rewrite(archive,unknown),env=env,good=False)
        self.assertFalse(data.exists())

    def test_configured_source_and_destination_symlinks_refused(self):
        bank=Path(self.app.env['MONEYHUB_BANK_DB']);real=self.root/'real-bank';bank.rename(real);bank.symlink_to(real)
        self.command('backup','--out',self.out,good=False)
        bank.unlink();real.rename(bank)
        archive=self.backup();data,env=self.destination();data.mkdir();(data/'receipts').symlink_to(self.data/'receipts')
        before=tree(self.data)
        self.command('restore',archive,'--force',env=env,good=False)
        self.assertEqual(tree(self.data),before)

    def test_wal_publication_before_and_after_writer_orders(self):

        fence=(self.data/'identity.lock').open('r+')
        fcntl.flock(fence,fcntl.LOCK_EX)
        proc=subprocess.Popen([str(BINARY),'backup','--out',str(self.out)],env=self.app.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            time.sleep(.2);self.assertIsNone(proc.poll())
            with sqlite3.connect(self.data/'hub.sqlite') as c:
                c.execute("INSERT OR REPLACE INTO settings VALUES('checkpoint-pair','epoch-7')")
            with sqlite3.connect(self.data/'passkeys.sqlite') as c:
                c.execute("INSERT OR REPLACE INTO meta VALUES('checkpoint-pair','epoch-7')")
        finally:fcntl.flock(fence,fcntl.LOCK_UN);fence.close()
        out,err=proc.communicate(timeout=30);self.assertEqual(proc.returncode,0,(out,err))
        archive=next(self.out.glob('*.tar.gz'))
        with tarfile.open(archive) as src:
            for name,table in [('hub.sqlite','settings'),('passkeys.sqlite','meta')]:
                path=self.root/name;path.write_bytes(src.extractfile(name).read())
                with sqlite3.connect(path) as c:self.assertEqual(c.execute(f"SELECT value FROM {table} WHERE key='checkpoint-pair'").fetchone(),('epoch-7',))

        self.out=self.root/'archives-2'
        bank=Path(self.app.env['MONEYHUB_BANK_DB'])
        with sqlite3.connect(bank) as c:
            c.execute('PRAGMA journal_mode=WAL');c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT transaction_id,amount_cents FROM transactions LIMIT 1').fetchone()
            c.execute('UPDATE transactions SET amount_cents=? WHERE transaction_id=?',(row[1]+1,row[0]))
            proc=subprocess.Popen([str(BINARY),'backup','--out',str(self.out)],env=self.app.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            time.sleep(.2);self.assertIsNone(proc.poll());c.commit()
        out,err=proc.communicate(timeout=30);self.assertEqual(proc.returncode,0,(out,err))
        archive=next(self.out.glob('*.tar.gz'))
        with tarfile.open(archive) as src:
            snap=self.root/'wal-bank';snap.write_bytes(src.extractfile('bank.sqlite').read())
        self.assertEqual(logical(snap),logical(bank))

    def test_checkpoint_during_repeated_wal_publication_keeps_financial_pair(self):
        bank=Path(self.app.env['MONEYHUB_BANK_DB'])
        with sqlite3.connect(bank) as c:
            txn,amount=c.execute('SELECT transaction_id,amount_cents FROM transactions LIMIT 1').fetchone()
            rows,total=c.execute('SELECT count(*),sum(amount_cents) FROM transactions').fetchone()
        started=threading.Event();errors=[]
        def writer():
            try:
                with (self.data/'identity.lock').open('r+') as fence, sqlite3.connect(bank) as money, sqlite3.connect(self.data/'hub.sqlite') as hub:
                    for epoch in range(1,31):
                        fcntl.flock(fence,fcntl.LOCK_EX)
                        try:
                            money.execute('UPDATE transactions SET amount_cents=? WHERE transaction_id=?',(amount+epoch,txn));money.commit()
                            hub.execute("INSERT OR REPLACE INTO settings VALUES('checkpoint-epoch',?)",(str(epoch),));hub.commit()
                        finally:fcntl.flock(fence,fcntl.LOCK_UN)
                        started.set();time.sleep(.01)
            except Exception as e:errors.append(repr(e));started.set()
        thread=threading.Thread(target=writer);thread.start();self.assertTrue(started.wait(5))
        try:archive=self.backup()
        finally:thread.join(timeout=10)
        self.assertFalse(thread.is_alive());self.assertEqual(errors,[])
        with tarfile.open(archive) as src:
            hub=self.root/'paired-hub';hub.write_bytes(src.extractfile('hub.sqlite').read())
            snapshot=self.root/'paired-bank';snapshot.write_bytes(src.extractfile('bank.sqlite').read())
        with sqlite3.connect(hub) as c:epoch=int(c.execute("SELECT value FROM settings WHERE key='checkpoint-epoch'").fetchone()[0])
        with sqlite3.connect(snapshot) as c:
            self.assertEqual(c.execute('SELECT amount_cents FROM transactions WHERE transaction_id=?',(txn,)).fetchone()[0],amount+epoch)
            self.assertEqual(c.execute('SELECT count(*),sum(amount_cents) FROM transactions').fetchone(),(rows,total+epoch))
        with sqlite3.connect(bank) as c:self.assertEqual(c.execute('SELECT count(*),sum(amount_cents) FROM transactions').fetchone(),(rows,total+30))

    def test_active_upload_drains_before_checkpoint_and_resumes_receipt_queue(self):
        photo=(Path(__file__).parent/'data/receipt-synthetic.jpg').read_bytes()
        session=self.app.api('GET','/api/session',cookie=self.cookie)
        conn=http.client.HTTPConnection('127.0.0.1',self.app.port,timeout=10)
        proc=None
        try:
            conn.putrequest('POST','/api/receipts/upload',skip_host=True)
            for name,value in {'Host':f'localhost:{self.app.port}','Origin':self.app.base,'Cookie':self.cookie,
                               'X-CSRF-Token':session['csrf_token'],'Content-Type':'image/jpeg','Content-Length':str(len(photo))}.items():
                conn.putheader(name,value)
            conn.endheaders();conn.send(photo[:12])
            for _ in range(100):
                if list((self.data/'receipts-inbox').glob('*.part')):break
                time.sleep(.02)
            else:self.fail('upload did not start streaming')
            proc=subprocess.Popen([str(BINARY),'backup','--out',str(self.out)],env=self.app.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            time.sleep(.2);self.assertIsNone(proc.poll(),'checkpoint must wait for a streaming upload')
            conn.send(photo[12:]);response=conn.getresponse();raw=response.read()
            self.assertLess(response.status,300,raw)
            out,err=proc.communicate(timeout=30);self.assertEqual(proc.returncode,0,(out,err))
            with tarfile.open(next(self.out.glob('*.tar.gz'))) as src:
                images=[m for m in src if m.name.startswith('receipts-inbox/') and m.name.endswith('.jpg')]
                self.assertEqual(len(images),1)
                self.assertEqual(src.extractfile(images[0]).read(),photo)
                self.assertIn('receipts-request',src.getnames())
                db=self.root/'upload-snapshot';db.write_bytes(src.extractfile('hub.sqlite').read())
                with sqlite3.connect(db) as c:
                    self.assertEqual(c.execute('SELECT count(*) FROM receipt_files').fetchone()[0],1)
        finally:
            conn.close()
            if proc and proc.poll() is None:proc.terminate();proc.wait(timeout=10)

    def fault_library(self):

        source=self.root/'fault.c';library=self.root/'fault.so'
        source.write_text(r'''#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
int rename(const char *from,const char *to) {
    int (*real_rename)(const char *,const char *)=dlsym(RTLD_NEXT,"rename");
    const char *target=getenv("CHECKPOINT_FAULT_DEST");
    if(target && !strcmp(target,to) && strstr(from,"-new")) {
        const char *mode=getenv("CHECKPOINT_FAULT_MODE");
        unsetenv("CHECKPOINT_FAULT_DEST");
        if(mode && !strcmp(mode,"crash")) { int result=real_rename(from,to); if(!result)_exit(77); return result; }
        errno=EIO;return -1;
    }
    return real_rename(from,to);
}
''')
        subprocess.run(['cc','-shared','-fPIC','-o',str(library),str(source),'-ldl'],check=True,capture_output=True)
        return library

    def test_failed_install_rolls_back_every_owned_role_and_keeps_undo(self):
        archive=self.backup();self.app.stop()
        with sqlite3.connect(self.data/'hub.sqlite') as c:c.execute("INSERT OR REPLACE INTO settings VALUES('after-checkpoint','retained')")
        before={name:logical(self.data/name) for name in ['hub.sqlite','passkeys.sqlite']}
        bank=Path(self.app.env['MONEYHUB_BANK_DB']);before_bank=logical(bank)
        key=(self.data/'session.key').read_bytes()
        env=dict(self.app.env,LD_PRELOAD=str(self.fault_library()),CHECKPOINT_FAULT_DEST=str(bank),CHECKPOINT_FAULT_MODE='error')
        result=self.command('restore',archive,'--force',env=env,good=False)
        self.assertIn('rollback errors: []',result.stdout)
        for name,value in before.items():self.assertEqual(logical(self.data/name),value)
        self.assertEqual(logical(bank),before_bank);self.assertEqual((self.data/'session.key').read_bytes(),key)
        self.assertFalse((self.data/'restore-journal.json').exists())
        self.assertFalse(list(self.root.rglob('.restore-*-new')))
        aside=next(self.data.glob('pre-restore-*'));self.assertEqual(logical(aside/'hub.sqlite'),before['hub.sqlite'])
        self.app.start();self.app.login()

    def test_unfinished_restore_refuses_headless_writers_before_any_effect(self):
        self.app.stop()
        incoming=self.root/'synthetic.csv'
        incoming.write_text('date,amount,description\n2030-06-15,-1.00,Synthetic purchase\n')
        commands=[('backup','--out',self.root/'blocked-archives'),
                  ('schedule','--once','--jobs','backup,audit,receipts'),
                  ('sync',),('intake',incoming),('migrate',),('classify',),
                  ('entry-add','--text','lunch $1 cash'),('receipts-match',),
                  ('receipts-categorize',),('import-statements',self.root/'empty.jsonl')]
        (self.root/'empty.jsonl').write_text('')
        (self.root/'empty.jsonl').chmod(0o600)
        for marker in ['restore-journal.json','restore-journal.json.pending']:
            journal=self.data/marker;journal.write_text('{"state":"installing"}')
            try:
                for command in commands:
                    with self.subTest(marker=marker,command=command[0]):
                        before={name:logical(self.data/name) for name in ['hub.sqlite','passkeys.sqlite']}
                        bank=logical(Path(self.app.env['MONEYHUB_BANK_DB']))
                        result=self.command(*command,good=False)
                        self.assertIn('unfinished restore',result.stdout+result.stderr)
                        for name,value in before.items():self.assertEqual(logical(self.data/name),value)
                        self.assertEqual(logical(Path(self.app.env['MONEYHUB_BANK_DB'])),bank)
                        self.assertFalse((self.root/'blocked-archives').exists())
            finally:journal.unlink()

    def test_interrupted_bank_install_cannot_replay_previous_wal_into_new_main(self):
        self.app.stop();bank=Path(self.app.env['MONEYHUB_BANK_DB'])
        with sqlite3.connect(bank) as c:c.execute('PRAGMA journal_mode=WAL')
        c.close()
        archive=self.backup()
        subprocess.run([sys.executable,'-c',
            'import os,sqlite3,sys;c=sqlite3.connect(sys.argv[1]);c.execute("PRAGMA journal_mode=WAL");c.execute("UPDATE transactions SET amount_cents=amount_cents+7 WHERE transaction_id=(SELECT min(transaction_id) FROM transactions)");c.commit();os._exit(0)',
            str(bank)],check=True)
        before=logical(bank)
        self.assertTrue(Path(str(bank)+'-wal').exists())
        env=dict(self.app.env,LD_PRELOAD=str(self.fault_library()),CHECKPOINT_FAULT_DEST=str(bank),CHECKPOINT_FAULT_MODE='crash')
        result=self.command('restore',archive,'--force',env=env,good=False);self.assertEqual(result.returncode,77)
        with sqlite3.connect(bank) as c:c.execute('SELECT count(*) FROM transactions').fetchone()
        c.close()
        self.command('migrate','--status')
        self.assertEqual(logical(bank),before)
        self.app.start();self.app.login()

    def test_live_scheduler_must_stop_before_offline_restore(self):
        archive=self.backup();self.app.stop()
        watermark=self.data/'schedule.json'
        self.assertFalse(watermark.exists())
        process=subprocess.Popen([str(BINARY),'schedule','--jobs','backup','--interval','3600'],
                                 env=self.app.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        self.app.procs.append(process)
        try:
            deadline=time.monotonic()+10
            while not watermark.exists() and process.poll() is None and time.monotonic()<deadline:time.sleep(.05)
            self.assertIsNone(process.poll())
            self.assertTrue(watermark.exists())
            result=self.command('restore',archive,'--force',good=False)
            self.assertIn('stop',result.stdout+result.stderr)
            self.assertFalse((self.data/'restore-journal.json').exists())
        finally:
            if process.poll() is None:process.terminate()
            process.communicate(timeout=10)

    def test_live_intake_must_stop_before_offline_restore(self):
        archive=self.backup();self.app.stop();folder=self.root/'watch-folder'
        process=subprocess.Popen([str(BINARY),'intake','--watch',str(folder)],
                                 env=self.app.env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        self.app.procs.append(process)
        try:
            deadline=time.monotonic()+10
            while not folder.exists() and process.poll() is None and time.monotonic()<deadline:time.sleep(.05)
            self.assertIsNone(process.poll())
            self.assertTrue(folder.is_dir())
            result=self.command('restore',archive,'--force',good=False)
            self.assertIn('stop',result.stdout+result.stderr)
            self.assertFalse((self.data/'restore-journal.json').exists())
        finally:
            if process.poll() is None:process.terminate()
            process.communicate(timeout=10)

    def test_relative_data_dir_refuses_without_creating_paths(self):
        self.app.stop();relative='relative-synthetic-data'
        result=subprocess.run([str(BINARY),'backup','--out',str(self.out)],
                              env=dict(self.app.env,MONEYHUB_DATA_DIR=relative),cwd=self.root,
                              capture_output=True,text=True,timeout=10)
        self.assertNotEqual(result.returncode,0)
        self.assertIn('absolute',result.stdout+result.stderr)
        self.assertFalse((self.root/relative).exists())

    def test_standalone_helper_refuses_unfinished_restore(self):
        self.app.stop();helper=BINARY.with_name('moneyhub-workers')
        self.assertTrue(helper.is_file())
        incoming=self.root/'empty-statements.jsonl';incoming.write_text('')
        incoming.chmod(0o600)
        for marker in ['restore-journal.json','restore-journal.json.pending']:
            journal=self.data/marker;journal.write_text('{"state":"installing"}')
            try:
                for command in [('import-statements',str(incoming)),('push-run','--queue'),('trial-push',)]:
                    with self.subTest(marker=marker,command=command[0]):
                        before={name:logical(self.data/name) for name in ['hub.sqlite','passkeys.sqlite']}
                        result=subprocess.run([str(helper),*command],env=self.app.env,
                                              capture_output=True,text=True,timeout=15)
                        self.assertNotEqual(result.returncode,0)
                        self.assertIn('unfinished restore',result.stdout+result.stderr)
                        for name,value in before.items():self.assertEqual(logical(self.data/name),value)
            finally:journal.unlink()

    def test_current_identity_present_only_in_wal_does_not_refuse_restore(self):
        archive=self.backup();self.app.stop();passkeys=self.data/'passkeys.sqlite'
        with sqlite3.connect(passkeys) as c:
            c.execute('PRAGMA journal_mode=DELETE');c.execute("UPDATE meta SET value='0' WHERE key='owner_ready'")
        c.close()
        subprocess.run([sys.executable,'-c',
            'import os,sqlite3,sys;c=sqlite3.connect(sys.argv[1]);c.execute("PRAGMA journal_mode=WAL");c.execute("UPDATE meta SET value=\'1\' WHERE key=\'owner_ready\'");c.commit();os._exit(0)',
            str(passkeys)],check=True)
        self.assertTrue(Path(str(passkeys)+'-wal').exists())
        self.command('restore',archive,'--force')
        self.app.start();self.app.login()

    def test_damaged_current_is_retained_and_fresh_destination_recovers(self):
        archive=self.backup();self.app.stop();bank=Path(self.app.env['MONEYHUB_BANK_DB'])
        bank.write_bytes(b'damaged synthetic bank')
        result=self.command('restore',archive,'--force',good=False)
        self.assertIn('empty',result.stdout+result.stderr)
        self.assertEqual(bank.read_bytes(),b'damaged synthetic bank')
        data,env=self.destination();self.command('restore',archive,env=env)
        self.assertTrue((data/'hub.sqlite').is_file())
        self.app.env=env;self.app.start();self.app.login()

    def interrupt(self, archive, dest, env=None):
        """kill -9 the restore right after it put the new `dest` in place."""
        env=dict(env or self.app.env,LD_PRELOAD=str(self.fault_library()),CHECKPOINT_FAULT_DEST=str(dest),CHECKPOINT_FAULT_MODE='crash')
        self.assertEqual(self.command('restore',archive,'--force',env=env,good=False).returncode,77)
        journal=Path(env['MONEYHUB_DATA_DIR'])/'restore-journal.json'
        self.assertEqual(json.loads(journal.read_text())['state'],'installing')
        return journal

    def leftovers(self):
        return [p for p in self.root.rglob('*') if p.name.startswith(('.restore-','restore-journal'))]

    def test_a_restore_killed_partway_puts_the_old_data_back_at_the_next_start(self):
        archive=self.backup();self.app.stop()
        with sqlite3.connect(self.data/'hub.sqlite') as c:c.execute("INSERT OR REPLACE INTO settings VALUES('after-checkpoint','crash-recovery')")
        c.close()
        bank=Path(self.app.env['MONEYHUB_BANK_DB'])
        stores=[self.data/'hub.sqlite',self.data/'passkeys.sqlite',bank]
        before=[logical(p) for p in stores];photo=(self.data/'receipts/synthetic.pending').read_bytes()
        for dest in (self.data/'hub.sqlite',bank,self.data/'receipts'):
            with self.subTest(killed_after=dest.name):
                self.interrupt(archive,dest)
                result=self.command('migrate','--status')
                self.assertIn('your data from before it was put back',result.stderr)
                self.assertEqual([logical(p) for p in stores],before)
                self.assertEqual((self.data/'receipts/synthetic.pending').read_bytes(),photo)
                self.assertEqual(self.leftovers(),[])
        self.app.start();self.app.login()

    def test_a_restore_killed_on_a_new_machine_can_simply_run_again(self):
        archive=self.backup();data,env=self.destination()
        self.interrupt(archive,data/'hub.sqlite',env)
        result=self.command('restore',archive,env=env)
        self.assertIn('run the restore again',result.stdout)
        self.assertEqual(logical(data/'hub.sqlite'),logical(self.data/'hub.sqlite'))
        self.assertEqual(logical(Path(env['MONEYHUB_BANK_DB'])),logical(Path(self.app.env['MONEYHUB_BANK_DB'])))
        self.assertEqual(self.leftovers(),[])

    def test_a_restore_killed_while_cleaning_up_keeps_the_restored_data(self):
        archive=self.backup();self.app.stop();wanted=logical(self.data/'hub.sqlite')
        with sqlite3.connect(self.data/'hub.sqlite') as c:c.execute("INSERT OR REPLACE INTO settings VALUES('after-checkpoint','x')")
        c.close()
        journal=self.interrupt(archive,self.data/'logos')
        # Finish the swap by hand, as the restore would have, then stop at the clean-up.
        state=json.loads(journal.read_text())
        for move in state['moves']:
            dest,old,new=(Path(move[k]) for k in ('dest','old','new'))
            if dest.exists() and not old.exists() and move['had_old']:dest.rename(old)
            if new.exists():new.rename(dest)
        journal.write_text(json.dumps(dict(state,state='committed')))
        self.app.start();self.app.login();self.app.stop()
        self.assertEqual(self.leftovers(),[])
        with sqlite3.connect(self.data/'hub.sqlite') as c:self.assertFalse(c.execute("SELECT 1 FROM settings WHERE key='after-checkpoint'").fetchone())
        c.close()

    def test_a_journal_for_another_folder_is_never_acted_on(self):
        archive=self.backup();self.app.stop()
        journal=self.interrupt(archive,self.data/'hub.sqlite');state=json.loads(journal.read_text())
        victim=self.root/'other.txt';victim.write_text('keep')
        for change in ({'dest':str(victim)},{'old':str(victim)},{'new':str(victim)}):
            with self.subTest(change=list(change)):
                journal.write_text(json.dumps(dict(state,moves=[dict(state['moves'][0],**change),*state['moves'][1:]])))
                self.assertIn('unfinished restore',self.command('migrate','--status',good=False).stderr)
                self.assertEqual(victim.read_text(),'keep')

    def test_a_backup_without_files_leaves_the_photos_in_place(self):
        archive=self.backup(no_files=True);self.app.stop()
        (self.data/'file-uploads').mkdir(exist_ok=True);(self.data/'file-uploads/later.upload').write_bytes(b'x')
        self.command('restore',archive,'--force')
        for role in ['receipts','intake','logos']:self.assertTrue((self.data/role/'synthetic.pending').is_file(),role)
        self.assertFalse((self.data/'file-uploads').exists())

    def test_an_upgrade_saves_the_databases_first(self):
        self.app.stop()
        hub=self.data/'hub.sqlite'
        with sqlite3.connect(hub) as c:  # what 0.1.0 had: version 22
            c.executescript("DROP VIEW budget_versions; DROP TRIGGER budget_stop; DROP TRIGGER budget_resume; DROP TRIGGER budget_move; DROP TRIGGER budget_drop; DROP TABLE budget_stops; DELETE FROM schema_migrations WHERE version>22")
        c.close();before=logical(hub);photo=self.data/'receipts/synthetic.pending'
        self.app.start();self.app.login();self.app.stop()
        saved=list((self.data/'backups').glob('moneyhub-before-v*.tar.gz'));self.assertEqual(len(saved),1)
        self.app.start();self.app.stop()
        self.assertEqual(len(list((self.data/'backups').iterdir())),1,'only an update makes one')
        self.command('restore',saved[0],'--force')
        self.assertEqual(logical(hub),before);self.assertTrue(photo.is_file())

    def test_an_upgrade_behind_a_linked_folder_still_saves_a_copy_and_starts(self):
        self.app.stop()
        with sqlite3.connect(self.data/'hub.sqlite') as c:c.executescript("DROP VIEW budget_versions; DROP TRIGGER budget_stop; DROP TRIGGER budget_resume; DROP TRIGGER budget_move; DROP TRIGGER budget_drop; DROP TABLE budget_stops; DELETE FROM schema_migrations WHERE version>22")
        c.close();self.data.rename(self.root/'big');self.data.symlink_to(self.root/'big')
        self.app.start();self.app.login();self.app.stop()
        copy=next((self.root/'big/backups').glob('moneyhub-before-v*'))
        with sqlite3.connect(copy/'hub.sqlite') as c:self.assertEqual(c.execute('SELECT max(version) FROM schema_migrations').fetchone()[0],22)
        c.close();self.assertTrue((copy/'bank.sqlite').is_file())

    def forget_version(self):
        """The program that used this data last was 0.1.1: it has the same database version and leaves no name."""
        with sqlite3.connect(self.data/'hub.sqlite') as c:c.execute("DELETE FROM settings WHERE key='app.version'")
        c.close()

    def copies(self):
        return sorted((self.data/'backups').glob('moneyhub-before-v*'))

    def test_an_update_with_the_same_database_version_saves_a_copy_too(self):
        self.app.stop();self.forget_version();before=logical(self.data/'hub.sqlite')
        self.app.start();self.app.login();self.app.stop()
        saved=self.copies();self.assertEqual(len(saved),1)
        self.app.start();self.app.stop();self.assertEqual(self.copies(),saved,'the same version makes no other')
        self.command('restore',saved[0],'--force')
        self.assertEqual(logical(self.data/'hub.sqlite'),before)
        self.app.start();self.app.stop()
        self.assertEqual(len(self.copies()),2,'the restored data is older again')

    def test_an_upgrade_that_keeps_failing_makes_one_copy(self):
        self.app.stop();hub=self.data/'hub.sqlite'
        with sqlite3.connect(hub) as c:  # version 22, with something in the way of step 23
            c.executescript("DROP VIEW budget_versions; DROP TRIGGER budget_stop; DROP TRIGGER budget_resume; DROP TRIGGER budget_move; DROP TRIGGER budget_drop; DROP TABLE budget_stops; DELETE FROM schema_migrations WHERE version>22; CREATE VIEW budget_stops AS SELECT 1 AS category")
        c.close()
        stopped=self.data/'backups/.backup-stopped/snapshot';stopped.mkdir(parents=True);(stopped/'bank.sqlite').write_bytes(b'x'*9999)
        for _ in range(3):
            self.assertIn('budget_stops',self.serve_error());time.sleep(1.05)
        self.assertEqual(len(self.copies()),1);self.assertEqual(list((self.data/'backups').iterdir()),self.copies(),'the stopped copy is gone')
        # The owner goes back to the older program and uses it. Then the old copy lacks that.
        with sqlite3.connect(hub) as c:c.execute("INSERT OR REPLACE INTO settings VALUES('later','kept')")
        c.close();self.serve_error();self.assertEqual(len(self.copies()),2)
        with sqlite3.connect(hub) as c:c.execute('DROP VIEW budget_stops')
        c.close();self.app.start();self.app.login();self.app.stop()
        self.assertFalse((self.data/'upgrade.json').exists() or (self.data/'upgrading').exists())
        with tarfile.open(self.copies()[-1]) as t,tempfile.TemporaryDirectory(dir=self.root) as d:
            t.extract('hub.sqlite',d,filter='data');self.assertIn("'later','kept'",'\n'.join(logical(Path(d)/'hub.sqlite')))

    def test_a_start_clears_what_a_finished_upgrade_left(self):
        self.app.stop();left=[self.data/'upgrading',self.data/'upgrade.json']
        left[0].write_text('1\n');left[1].write_text('{}')
        self.app.start();self.assertEqual([p.name for p in left if p.exists()],[]);self.assertEqual(self.copies(),[])

    def test_a_copy_name_that_is_taken_only_costs_a_moment(self):
        """The program was stopped right after it made the copy, and is started again within the same second."""
        version=self.command('--version').stdout.split()[-1]
        for folder in (False,True):
            self.app.stop();self.forget_version()
            if folder:
                self.data.rename(self.root/'big');self.data.symlink_to(self.root/'big')  # a linked folder gets plain copies
                bank=self.data/'bank.sqlite';shutil.copy(self.app.env['MONEYHUB_BANK_DB'],bank);self.app.env['MONEYHUB_BANK_DB']=str(bank)
            backups=self.data/'backups';backups.mkdir(exist_ok=True);old=set(self.copies());now=time.time()
            for n in range(2):
                p=backups/(time.strftime(f'moneyhub-before-v{version}-%Y%m%dT%H%M%SZ',time.gmtime(now+n))+('' if folder else '.tar.gz'))
                if p in old:continue
                old.add(p)
                if folder:p.mkdir();(p/'hub.sqlite').write_bytes(b'x')
                else:p.write_bytes(b'x')
            self.app.start();made=set(self.copies())-old
            self.assertEqual([p.is_dir() for p in made],[folder],'one copy, of the usual kind')

    def test_only_the_newest_copies_from_upgrades_stay(self):
        self.app.stop();backups=self.data/'backups';backups.mkdir(exist_ok=True)
        old=[backups/f'moneyhub-before-v0.1.{n}-2020010{n}T000000Z' for n in range(1,6)]
        for p in old:p.mkdir();(p/'hub.sqlite').write_bytes(b'x')
        daily=backups/'moneyhub-20200101T000000Z.tar.gz';daily.write_bytes(b'x')
        self.forget_version();self.app.start();self.app.stop()
        self.assertEqual([p for p in self.copies() if p in old],old[-2:]);self.assertEqual(len(self.copies()),3);self.assertTrue(daily.exists())

    def test_a_copy_that_is_a_folder_goes_back_as_the_guide_says(self):
        """Runs the guide's own lines."""
        self.app.stop();self.forget_version()
        self.data.rename(self.root/'big');self.data.symlink_to(self.root/'big')  # a linked folder gets plain copies
        bank=self.data/'bank.sqlite';shutil.copy(self.app.env['MONEYHUB_BANK_DB'],bank);self.app.env['MONEYHUB_BANK_DB']=str(bank)
        before=[logical(self.data/n) for n in ('hub.sqlite','bank.sqlite','passkeys.sqlite')]
        self.app.start();cookie=self.app.login()
        self.app.api('POST','/api/bills',{'label':'After the update','amount_cents':100,'due_day':3},cookie=cookie,status=201);self.app.stop()
        copy=self.copies()[0];self.assertTrue(copy.is_dir())
        guide=(Path(__file__).parents[1]/'docs/install.md').read_text().split('**If the copy is a folder**')[1]
        lines=guide.split('```sh\n')[1].split('```')[0].replace('moneyhub-before-v0.1.3-20270115T080000Z',copy.name)
        subprocess.run(['sh','-eu','-c',lines],cwd=self.data,check=True)
        self.assertEqual([logical(self.data/n) for n in ('hub.sqlite','bank.sqlite','passkeys.sqlite')],before)
        self.assertEqual(stat.S_IMODE((self.data/'hub.sqlite').stat().st_mode),0o600)
        self.app.start();self.app.login()

    def test_saving_goes_on_while_a_large_backup_runs(self):
        with sqlite3.connect(self.app.env['MONEYHUB_BANK_DB']) as c:  # 16 MB
            c.execute('CREATE TABLE filler(x)');c.executemany('INSERT INTO filler VALUES(?)',((os.urandom(4000),) for _ in range(4000)))
        c.close()
        done=subprocess.Popen([str(BINARY),'schedule','--once','--jobs','backup'],env=self.app.env,stdout=subprocess.PIPE,text=True)
        waits=[]
        while done.poll() is None:
            start=time.monotonic()
            self.app.api('POST','/api/bills',{'label':f'During {len(waits)}','amount_cents':100,'due_day':3},cookie=self.cookie,status=201)
            waits.append(time.monotonic()-start)
        self.assertIn('ok',done.communicate()[0]);self.assertLess(max(waits),3)

    def test_a_photo_deleted_during_a_backup_is_still_in_it(self):
        """The file goes right after the databases were read. The backup must match them."""
        for n in range(40):(self.data/f'receipts/p{n}.jpg').write_bytes(os.urandom(500_000))
        names={p.name for p in (self.data/'receipts').iterdir()}
        done=subprocess.Popen([str(BINARY),'backup','--out',str(self.out)],env=self.app.env,stdout=subprocess.PIPE,text=True)
        while done.poll() is None and not list(self.out.glob('.backup-*/.linked-*/40')):time.sleep(.0005)
        for n in range(40):(self.data/f'receipts/p{n}.jpg').unlink()
        self.assertEqual(done.wait(20),0,done.stdout.read())
        with tarfile.open(next(self.out.glob('*.tar.gz'))) as t:
            self.assertEqual({Path(n).name for n in t.getnames() if n.startswith('receipts/')},names)

    def test_a_first_backup_that_meets_a_running_sync_is_not_a_fault(self):
        with open(self.data/'heavy.lock','a') as held:
            fcntl.flock(held,fcntl.LOCK_EX);self.command('schedule','--once','--jobs','backup',good=False)
            self.assertEqual(self.app.api('GET','/api/meta',cookie=self.cookie)['backup'],{'last_ok_at':None,'late':False,'error':None})
            state=json.loads((self.data/'schedule.json').read_text());job=state['jobs']['backup']
            job['since']='2020-01-01T00:00:00+00:00';(self.data/'schedule.json').write_text(json.dumps(state))
            self.assertTrue(self.app.api('GET','/api/meta',cookie=self.cookie)['backup']['late'],'but not for days')
        job['at']=time.strftime('%Y-%m-%dT%H:%M:%S+00:00',time.gmtime(time.time()-61));(self.data/'schedule.json').write_text(json.dumps(state))
        self.assertIn('"state": "ok"',self.command('schedule','--once','--jobs','backup').stdout,'and the next try is a minute later')

    def test_the_warning_ends_when_the_backup_job_is_turned_off(self):
        ago=lambda h:time.strftime('%Y-%m-%dT%H:%M:%S+00:00',time.gmtime(time.time()-h*3600))
        jobs={'backup':{'at':ago(72),'state':'ok','error':None,'ok_at':ago(72)},'push':{'at':ago(72),'state':'ok','error':None}}
        def late():
            (self.data/'schedule.json').write_text(json.dumps({'jobs':jobs}))
            return self.app.api('GET','/api/meta',cookie=self.cookie)['backup']['late']
        self.assertTrue(late(),'every job stopped')
        jobs['push']['at']=ago(0);self.assertFalse(late(),'the others run without it')
        jobs['backup']['started']=ago(1);self.assertTrue(late(),'it starts, but never comes to an end')
        jobs['backup'].update(at=ago(1),state='failed',error='RuntimeError: No space left on device');self.assertTrue(late(),'it runs, but fails')

    def test_backups_dated_by_a_wrong_clock_do_not_push_out_new_ones(self):
        backups=self.data/'backups';backups.mkdir(exist_ok=True);now=time.time()
        name=lambda t:backups/time.strftime('moneyhub-%Y%m%dT%H%M%SZ.tar.gz',time.gmtime(t))
        def plant(t):name(t).write_bytes(b'x');os.utime(name(t),(t,t));return name(t)
        real=[plant(now-86400*n) for n in range(1,7)]
        for n in range(2,42):plant(now+86400*n)
        self.command('schedule','--once','--jobs','backup')
        made=[p for p in backups.iterdir() if p.stat().st_size>1]
        self.assertEqual(len(made),1,"today's backup is there");self.assertTrue(all(p.exists() for p in real))
        self.assertLessEqual(len(list(backups.iterdir())),22)

    def test_a_worker_that_dies_in_the_backup_leaves_a_try_behind(self):
        old=time.strftime('%Y-%m-%dT%H:%M:%S+00:00',time.gmtime(time.time()-72*3600));state=self.data/'schedule.json'
        state.write_text(json.dumps({'jobs':{'backup':{'at':old,'state':'ok','error':None,'ok_at':old},'push':{'at':old,'state':'ok','error':None}}}))
        photos=self.data/'receipts';photos.mkdir(exist_ok=True)
        for n in range(40):(photos/f'{n}.jpg').write_bytes(os.urandom(4_000_000))
        process=subprocess.Popen([str(BINARY),'schedule','--once','--jobs','backup'],env=self.app.env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        until=time.monotonic()+20
        while time.monotonic()<until and 'started' not in state.read_text():time.sleep(.005)
        process.kill();process.wait()
        jobs=json.loads(state.read_text());self.assertEqual(jobs['jobs']['backup']['at'],old,'the backup did not end')
        jobs['jobs']['push']['at']=time.strftime('%Y-%m-%dT%H:%M:%S+00:00',time.gmtime());state.write_text(json.dumps(jobs))
        self.assertTrue(self.app.api('GET','/api/meta',cookie=self.cookie)['backup']['late'])

    def test_start_problems_are_said_plainly(self):
        self.app.stop();hub=self.data/'hub.sqlite'
        with sqlite3.connect(hub) as c:c.execute("INSERT INTO schema_migrations VALUES(999,'later','x')")
        c.close()
        self.assertIn('newer Plainbook',self.serve_error())
        hub.write_bytes(hub.read_bytes()[:20000])
        self.assertIn('is damaged',self.serve_error())
        if os.getuid():
            hub.chmod(0)
            self.assertIn('must own the data folder',self.serve_error())

    def serve_error(self):
        (self.root/'server.log').write_text('');self.app.start(fail=True);self.app.procs.clear()
        return (self.root/'server.log').read_text()

    def test_the_app_reports_a_daily_backup_that_fails(self):
        self.assertIsNone(self.app.api('GET','/api/meta',cookie=self.cookie)['backup'])
        (self.data/'intake/unsafe\\name').write_bytes(b'unreadable path')
        self.command('schedule','--once','--jobs','backup',good=False)
        state=self.app.api('GET','/api/meta',cookie=self.cookie)['backup']
        self.assertTrue(state['late']);self.assertIsNone(state['last_ok_at']);self.assertTrue(state['error'])
        (self.data/'intake/unsafe\\name').unlink();(self.data/'schedule.json').unlink()
        self.command('schedule','--once','--jobs','backup')
        state=self.app.api('GET','/api/meta',cookie=self.cookie)['backup']
        self.assertFalse(state['late']);self.assertTrue(state['last_ok_at']);self.assertIsNone(state['error'])


def main():
    global BINARY
    p=argparse.ArgumentParser();p.add_argument('binary',type=Path);p.add_argument('--out',type=Path)
    args,rest=p.parse_known_args();BINARY=args.binary.resolve()
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(Checkpoints))
    receipt={'tests':result.testsRun,'failures':len(result.failures),'errors':len(result.errors),'ok':result.wasSuccessful(),
             'binary_sha256':hashlib.sha256(BINARY.read_bytes()).hexdigest()}
    if args.out:args.out.write_text(json.dumps(receipt,indent=2))
    print(json.dumps(receipt),flush=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)

if __name__=='__main__':main()
