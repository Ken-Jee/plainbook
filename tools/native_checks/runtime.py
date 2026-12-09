import argparse
from datetime import date
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time

def run(reference,binary):
    sys.path.insert(0,str(reference))
    from moneyhub_oss import fixture
    from moneyhub_oss.api import Hub
    from moneyhub_oss.config import Config
    checks=[]
    with tempfile.TemporaryDirectory(prefix='money-runtime-') as tmp:
        root=Path(tmp);data=root/'data';data.mkdir();bank=data/'bank.sqlite';fixture.build(bank,date(2030,6,15))
        hub=Hub(Config(data_dir=data,bank_db=bank,no_auth=True));hub.close()
        env={k:v for k,v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(data),MONEYHUB_BANK_DB=str(bank),MONEYHUB_NO_AUTH='1',MONEYHUB_TODAY='2030-06-15',MONEYHUB_BIND='127.0.0.1',MONEYHUB_PYTHON='/absent-python',MONEYHUB_PLUGIN_PYTHON='/absent-python')
        def cli(*args,extra=None,ok=True):
            proc=subprocess.run([str(binary),*args],env=env|dict(extra or {}),capture_output=True,text=True,timeout=30)
            assert (proc.returncode==0)==ok,(args,proc.returncode,proc.stdout[-1000:],proc.stderr[-1000:])
            return proc.stdout
        def rows(out):return {name:json.loads(raw) for name,raw in (line.split(': ',1) for line in out.splitlines() if ': {' in line)}
        for command in ('sync-run', 'receipts-worker', 'receipts-smoke'):
            for argv in ([str(binary), command],):
                refused = subprocess.run(argv, cwd=reference, env=env, capture_output=True, timeout=15)
                assert refused.returncode == 2, (command, refused.returncode)
        checks.append('private-only-commands-refused')
        with sqlite3.connect(data/'hub.sqlite') as connection:
            before_trials = connection.execute('SELECT * FROM bills ORDER BY id').fetchall()
        cli('trials-suggest', '--dry-run')
        with sqlite3.connect(data/'hub.sqlite') as connection:
            assert connection.execute('SELECT * FROM bills ORDER BY id').fetchall() == before_trials
        checks.append('trial-dry-run-does-not-change-bills')
        assert 'nothing to schedule' in cli('schedule','--once','--jobs','sync,receipts',extra={'MONEYHUB_RECEIPTS':'0'});checks.append('skip-disabled-jobs')
        result=rows(cli('schedule','--dry-run'))
        assert set(result)=={'push','receipts','backup','audit','uploads'} and all(r=={'state':'due'} for r in result.values())
        assert not (data/'schedule.json').exists();checks.append('dry-run-no-job-or-state-write')
        cli('schedule','--once','--jobs','nope',ok=False);checks.append('unknown-job-refused')
        first=rows(cli('schedule','--once','--jobs','push,audit'))
        assert first['push']['state']=='ok' and first['push']['due']==0
        assert first['audit']['chain'] is True
        assert all(row['state']=='wait' for row in rows(cli('schedule','--once','--jobs','push,audit')).values())
        assert (data/'schedule.json').stat().st_mode & 0o777==0o600;checks.append('push-audit-wait-private-state')
        assert 'bytes' in rows(cli('schedule','--once','--jobs','backup'))['backup'];checks.append('backup-registered-and-runs')
        assert rows(cli('schedule','--once','--jobs','receipts',extra={'MONEYHUB_RECEIPTS':'1'}))['receipts']['matched']==0;checks.append('receipt-job-native-empty-store')
        result=rows(cli('schedule','--once','--jobs','sync',extra={'MONEYHUB_BANK_SOURCE':'demo'}))
        assert result['sync']['state']=='ok' and result['sync']['added']>0;checks.append('demo-sync-job')
        assert rows(cli('schedule','--once','--jobs','push','--interval','-1'))['push']['state']=='ok';checks.append('interval-override')
        proc=subprocess.Popen([str(binary),'schedule','--jobs','sync,receipts'],env=env|{'MONEYHUB_RECEIPTS':'0'},stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            time.sleep(.2);assert proc.poll() is None;proc.send_signal(signal.SIGINT);out,err=proc.communicate(timeout=5);assert proc.returncode==0,(out,err)
        finally:
            if proc.poll() is None:proc.kill();proc.wait()
        checks.append('empty-scheduler-idles-and-stops')

        with socket.socket() as sock:sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        proc=subprocess.Popen([str(binary),'demo','--bind','127.0.0.1','--port',str(port)],env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        try:
            until=time.monotonic()+20
            while True:
                if proc.poll() is not None:raise AssertionError(proc.communicate())
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=.1):break
                except OSError:
                    if time.monotonic()>until:raise TimeoutError('demo startup')
                    time.sleep(.05)
            for path in ('/api/home','/api/planner','/api/transactions','/api/checks','/api/views','/'):
                conn=http.client.HTTPConnection('127.0.0.1',port,timeout=10);conn.request('GET',path);response=conn.getresponse();body=response.read();conn.close();assert response.status==200,(path,response.status,body[-1000:])
            with sqlite3.connect(data/'demo/hub.sqlite') as c:
                from .migrations import catalog
                assert c.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == catalog(reference)[-1][0]
                assert c.execute("SELECT count(*) FROM bills WHERE source='list'").fetchone()[0]==12
                assert c.execute("SELECT count(*) FROM merchants WHERE source='model'").fetchone()[0]>0
                assert c.execute("SELECT count(*) FROM merchants WHERE source NOT IN ('model','user')").fetchone()[0]==0
            checks.append('native-demo-seed-and-six-http-routes')
            assert (data/'hub.sqlite').exists() and (data/'demo/bank.sqlite').exists()
            checks.append('demo-contained-in-data-subfolder')
        finally:
            proc.terminate()
            try:proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:proc.kill();proc.communicate()
    return {'checks':len(checks),'passed':checks,'python_core_calls':0}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--reference',type=Path,required=True);p.add_argument('--rust',type=Path,required=True);p.add_argument('--out',type=Path,required=True);a=p.parse_args();result=run(a.reference.resolve(),a.rust.resolve());a.out.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
