import argparse
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

def run(reference, pure):
    sys.path.insert(0, str(reference))
    from moneyhub_oss import fixture
    from moneyhub_oss.api import Hub
    from moneyhub_oss.config import Config
    cases = [('none', 'none', None, 200, 0, 12, True), ('missing', 'webhook', None, 200, 0, 12, True), ('insecure', 'webhook', 'http://hooks.example.test', 200, 0, 12, True), ('unknown', 'smoke-signals', None, 200, 0, 12, True), ('no-webpush-key', 'webpush', None, 200, 0, 12, True)]
    cases += [(f'http-{status}', 'webhook', 'https://hooks.example.test/x', status, 0, 12, True) for status in (200, 201, 204, 299, 302, 400, 404, 429, 500, 503, None)]
    cases += [('retry-exhausted', 'webhook', 'https://hooks.example.test/x', 500, 2, 12, True), ('private-body', 'webhook', 'https://hooks.example.test/x', 200, 0, 12, False), ('quiet', 'webhook', 'https://hooks.example.test/x', 200, 0, 23, True)]
    with tempfile.TemporaryDirectory(prefix='money-notifier-') as tmp:
        root = Path(tmp)
        bank = root / 'bank.sqlite'
        fixture.build(bank, date(2030, 6, 15))
        for name, kind, hook, status, attempts, hour, amounts in cases:
            data = root / name
            cfg = Config(data_dir=data, bank_db=bank, no_auth=True, notifier=kind)
            hub = Hub(cfg)
            now = datetime(2030, 6, 15, hour, 0, tzinfo=timezone.utc)
            hub.hub.execute('INSERT INTO push_events(key,kind,title,body,body_private,url,created_at,not_before,expires_at,attempts) VALUES(?,?,?,?,?,?,?,?,?,?)', ('bill:x', 'bill', 'Synthetic title', 'amount 1.00', 'private body', '#/home', now.isoformat(), now.isoformat(), (now + timedelta(hours=2)).isoformat(), attempts))
            if not amounts:
                hub.hub.execute("INSERT INTO settings VALUES('push.prefs',?)", (json.dumps({'amounts': False}),))
            env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
            env.update(MONEYHUB_DATA_DIR=str(data), MONEYHUB_BANK_DB=str(bank), MONEYHUB_NO_AUTH='1', MONEYHUB_NOTIFIER=kind)
            if hook:
                env['MONEYHUB_NOTIFY_WEBHOOK_URL'] = hook
            subprocess.run([str(pure.with_name('moneyhub')),'migrate'],env=env,check=True,capture_output=True)
            proc = subprocess.run([str(pure)], input=json.dumps({'seconds': int(now.timestamp()), 'offset': 0, 'status': status}) + '\n', env=env, text=True, capture_output=True, timeout=20)
            assert proc.returncode == 0, proc.stderr
            response = json.loads(proc.stdout)
            assert 'error' not in response, response
            result, posted = (response['result'], response['posted'])
            rows = [tuple(r) for r in hub.hub.execute('SELECT key,state,attempts,sent_at FROM push_events')]
            enabled = kind == 'webhook' and hook is not None and hook.startswith('https://') and hour == 12
            if not enabled:
                assert posted == [] and rows[0][1] == 'queued', (name, result, rows)
            else:
                delivered = status is not None and 200 <= status < 300
                retry = status is None or status == 429 or status >= 500
                state = 'sent' if delivered else 'queued' if retry and attempts + 1 < 3 else 'failed'
                assert rows[0][1] == state and rows[0][2] == attempts + 1, (name, result, rows)
                assert result['sent'] == int(delivered) and len(posted) == 1, (name, result, posted)
                if not amounts:
                    assert 'private body' in str(posted) and 'amount 1.00' not in str(posted)
            hub.close()
    return {'cases': len(cases), 'passed': len(cases), 'network_calls': 0}
if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--reference', type=Path, required=True)
    p.add_argument('--pure', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    a = p.parse_args()
    result = run(a.reference.resolve(), a.pure.resolve())
    a.out.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
