import argparse
from datetime import date
import gzip
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time

def run(reference,binary):
    sys.path.insert(0,str(reference))
    from moneyhub_oss import fixture
    with tempfile.TemporaryDirectory(prefix='money-assets-') as tmp:
        root=Path(tmp);standalone=root/'moneyhub';shutil.copy2(binary,standalone)
        bank=root/'bank.sqlite';fixture.build(bank,date(2030,6,15))
        with socket.socket() as s:s.bind(('127.0.0.1',0));port=s.getsockname()[1]
        env={k:v for k,v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(root/'data'),MONEYHUB_BANK_DB=str(bank),MONEYHUB_NO_AUTH='1',MONEYHUB_BIND='127.0.0.1',MONEYHUB_PORT=str(port),MONEYHUB_PYTHON='/absent-python',MONEYHUB_PLUGIN_PYTHON='/absent-python')
        proc=subprocess.Popen([str(standalone),'serve'],cwd=root,env=env,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
        try:
            until=time.monotonic()+15
            while True:
                if proc.poll() is not None:raise AssertionError(proc.communicate())
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=.1):break
                except OSError:
                    if time.monotonic()>until:raise TimeoutError('native startup')
                    time.sleep(.05)
            checks=[]
            for source in sorted((reference/'moneyhub_oss/static').rglob('*')):
                if not source.is_file() or source.suffix=='.txt' or source.name=='connect.html':continue
                name=source.relative_to(reference/'moneyhub_oss/static').as_posix()
                conn=http.client.HTTPConnection('127.0.0.1',port,timeout=5);conn.request('GET','/'+name,headers={'Accept-Encoding':'gzip'});response=conn.getresponse();body=response.read();encoding=response.getheader('Content-Encoding');ct=response.getheader('Content-Type');conn.close()
                assert response.status==200,(name,response.status)
                if encoding=='gzip':body=gzip.decompress(body)
                expected=source.read_bytes()
                if name in ('index.html','sw.js','agents.html'):
                    assert b'__VERSION__' not in body and len(body)>0
                else:assert body==expected,(name,len(body),len(expected))
                if source.suffix=='.js':assert ct.startswith('text/javascript'),(name,ct)
                checks.append(name)
            conn=http.client.HTTPConnection('127.0.0.1',port,timeout=5);conn.request('GET','/agents');response=conn.getresponse();body=response.read();conn.close();assert response.status==200 and b'agents.js' in body;checks.append('agents-route')
        finally:
            proc.terminate()
            try:proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:proc.kill();proc.communicate()
    return {'assets':checks,'python_core_calls':0,'runtime_checkout_required':False}

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--reference',type=Path,required=True);p.add_argument('--rust',type=Path,required=True);p.add_argument('--out',type=Path,required=True);a=p.parse_args();result=run(a.reference.resolve(),a.rust.resolve());a.out.write_text(json.dumps(result,indent=2)+'\n');print(json.dumps(result))
