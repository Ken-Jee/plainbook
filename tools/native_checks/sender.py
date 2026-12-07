import argparse
from datetime import date
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

def run(reference, binary):
    sys.path.insert(0, str(reference))
    from moneyhub_oss import fixture
    from moneyhub_oss.api import Hub
    from moneyhub_oss.config import Config
    from tests.test_push import Rfc8291AndVapid as Keys
    cases = [('none', 'none', None, 200, False, 0), ('missing-hook', 'webhook', None, 200, False, 0), ('insecure-hook', 'webhook', 'http://example.invalid', 200, False, 0), ('unknown', 'smoke-signals', None, 200, False, 0)]
    cases += [(f'hook-{status}', 'webhook', 'https://hooks.example.test/x', status, False, 0) for status in (200, 204, 302, 400, 429, 500, None)]
    cases += [(f'push-{status}', 'webpush', None, status, False, 0) for status in (200, 201, 202, 302, 400, 404, 410, 429, 500, None)]
    cases += [('refused-device', 'webpush', None, 201, True, 0), ('drop-after-five', 'webpush', None, 400, False, 4)]
    with tempfile.TemporaryDirectory(prefix='money-public-sender-') as temporary:
        root = Path(temporary)
        bank = root / 'bank.sqlite'
        fixture.build(bank, date(2030, 6, 15))
        for name, kind, hook, status, refused, failures in cases:
            data = root / name
            cfg = Config(data_dir=data, bank_db=bank, no_auth=True, notifier=kind)
            hub = Hub(cfg)
            if kind == 'webpush':
                endpoint = 'https://unknown.example.test/x' if refused else 'https://web.push.apple.com/synthetic-device'
                hub.hub.execute('INSERT INTO push_subscriptions(endpoint,p256dh,auth,vapid_pub,device,created_at,failures) VALUES(?,?,?,?,?,?,?)', (endpoint, Keys.UA_PUBLIC, Keys.AUTH, Keys.AS_PUBLIC, 'synthetic', '2030-06-01T00:00:00+00:00', failures))
            env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
            env.update(MONEYHUB_DATA_DIR=str(data), MONEYHUB_BANK_DB=str(bank), MONEYHUB_NO_AUTH='1', MONEYHUB_NOTIFIER=kind, MONEYHUB_VAPID_KEY=Keys.AS_PRIVATE)
            if hook:
                env['MONEYHUB_NOTIFY_WEBHOOK_URL'] = hook
            subprocess.run([str(binary.with_name('moneyhub')),'migrate'],env=env,check=True,capture_output=True)
            request = {'operation': 'send', 'seconds': 0, 'offset': 0, 'status': status, 'title': 'Synthetic trial', 'body': 'Synthetic reminder', 'url': None}
            done = subprocess.run([str(binary)], input=json.dumps(request) + '\n', env=env, capture_output=True, text=True, timeout=20)
            assert done.returncode == 0, done.stderr
            result = json.loads(done.stdout)
            devices = [tuple(row) for row in hub.hub.execute('SELECT last_ok_at,last_status,failures FROM push_subscriptions ORDER BY id')]
            if name in ('missing-hook', 'insecure-hook', 'unknown'):
                assert 'error' in result, (name, result)
            else:
                sent = kind == 'webhook' and status is not None and 200 <= status < 300 or kind == 'webpush' and not refused and status in (200, 201, 202)
                retry = kind != 'none' and not refused and (status is None or status == 429 or status >= 500)
                assert result['result']['sent'] == sent and result['result']['retry'] == retry, (name, result)
                assert len(result['posted']) == int(kind == 'webhook')
                assert result['push_posts'] == int(kind == 'webpush' and not refused)
                if kind == 'webpush':
                    dropped = refused or status in (404, 410) or failures == 4 and status == 400
                    assert len(devices) == int(not dropped), (name, devices)
                    assert result['result']['dropped'] == int(dropped), (name, result)
                    if devices:
                        assert devices[0][2] == (0 if sent else failures if retry else failures + 1), (name, devices)
            hub.close()
    return {'cases': len(cases), 'passed': len(cases), 'external_requests': 0}
if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--reference', type=Path, required=True)
    parser.add_argument('--rust', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    result = run(args.reference.resolve(), args.rust.resolve())
    args.out.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
