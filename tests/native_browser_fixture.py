import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request


def ensure_native(cls):
    binary = os.environ.get('MONEYHUB_TEST_NATIVE_BIN')
    if not binary:
        return False
    if not hasattr(cls, '_native_cfg'):
        raise RuntimeError('This fixture has no native server setup')
    if getattr(cls, '_native_process', None) is not None:
        return True
    cfg = cls._native_cfg
    env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
    env.update(MONEYHUB_BANK_DB=str(cfg.bank_db), MONEYHUB_DATA_DIR=str(cfg.data_dir),
               MONEYHUB_NO_AUTH='1', MONEYHUB_NOTIFIER='none', MONEYHUB_TODAY=cls._native_today,
               MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1]/'moneyhub_oss/static'),
               MONEYHUB_HELPER_DIR=str(Path(cls.tmp.name)/'helper'))
    if getattr(cfg, 'link_helper_env', None):
        env['MONEYHUB_LINK_HELPER'] = cfg.link_helper_env
    port = urllib.parse.urlsplit(cls.base).port
    with (Path(cls.tmp.name)/'native-server.log').open('a') as log:
        cls._native_process = subprocess.Popen([binary, 'serve', '--bind', '127.0.0.1', '--port', str(port)], env=env, stdout=log, stderr=log)
    for _ in range(100):
        if cls._native_process.poll() is not None:
            raise AssertionError((Path(cls.tmp.name)/'native-server.log').read_text())
        try:
            status, body = request(cls, 'GET', '/api/accounts')
            assert status == 200, (status, body)
            print('native browser fixture', cls.__name__, cls._native_process.pid, hashlib.sha256(Path(binary).read_bytes()).hexdigest())
            return True
        except OSError:
            time.sleep(.1)
    stop_native(cls)
    raise AssertionError('Native browser fixture did not start')


def request(cls, method, path, body=None, query=None):
    if query:
        path += '?' + urllib.parse.urlencode(query, doseq=True)
    req = urllib.request.Request(cls.base+path, method=method,
                                 headers={'Content-Type': 'application/json', 'Origin': cls.base},
                                 data=None if body is None else json.dumps(body).encode())
    try:
        response = urllib.request.urlopen(req, timeout=30)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        return response.status, json.load(response)


def stop_native(cls):
    process = getattr(cls, '_native_process', None)
    if process is not None:
        process.terminate()
        process.wait(timeout=10)
        assert process.returncode == 0, process.returncode
        cls._native_process = None
