import argparse
from datetime import date, datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

def run(reference, binary):
    sys.path.insert(0, str(reference))
    from moneyhub_oss import fixture, trials
    from moneyhub_oss.api import Hub
    from moneyhub_oss.config import Config
    cases = [('none', 'none', 200, 9, False, 'confirmed'), ('delivered', 'webhook', 201, 9, False, 'confirmed'), ('failed', 'webhook', 500, 9, False, 'confirmed'), ('quiet', 'webhook', 201, 23, False, 'confirmed'), ('dry-run', 'webhook', 201, 9, True, 'confirmed'), ('unconfirmed', 'webhook', 201, 9, False, 'suggested')]
    with tempfile.TemporaryDirectory(prefix='money-public-trial-') as temporary:
        root = Path(temporary)
        bank = root / 'bank.sqlite'
        fixture.build(bank, date(2030, 6, 15))
        for name, kind, status, hour, dry_run, state in cases:
            data = root / name
            cfg = Config(data_dir=data, bank_db=bank, no_auth=True, notifier=kind)
            hub = Hub(cfg)
            hub.hub.execute("INSERT INTO bills(label,due_day,amount_cents,variable,source,created_at,updated_at,kind,cadence,next_date,state,confirmed_at,trial_state,trial_ends_on) VALUES('Synthetic trial',21,999,0,'manual','x','x','subscription','monthly','2030-06-21','confirmed','x',?,'2030-06-21')", (state,))
            env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
            env.update(MONEYHUB_DATA_DIR=str(data), MONEYHUB_BANK_DB=str(bank), MONEYHUB_NO_AUTH='1', MONEYHUB_NOTIFIER=kind, MONEYHUB_NOTIFY_WEBHOOK_URL='https://hooks.example.test/trials')
            subprocess.run([str(binary.with_name('moneyhub')),'migrate'],env=env,check=True,capture_output=True)
            now = datetime(2030, 6, 15, hour, 30)
            results = []
            for _pass in range(2):
                request = {'operation': 'trial', 'seconds': int(now.replace(tzinfo=timezone.utc).timestamp()), 'offset': 0, 'status': status, 'url': None, 'dry_run': dry_run}
                done = subprocess.run([str(binary)], input=json.dumps(request) + '\n', env=env, capture_output=True, text=True, timeout=20)
                assert done.returncode == 0, done.stderr
                response = json.loads(done.stdout)
                path = data / trials.STATE_FILE
                results.append((response, json.loads(path.read_text()) if path.exists() else None, path.stat().st_mode & 511 if path.exists() else None))
            delivered = name == 'delivered'
            assert results[0][0]['result']['sent'] == int(delivered), (name, results)
            assert results[1][0]['result']['sent'] == 0, (name, results)
            assert results[0][0]['result']['due'] == int(state == 'confirmed'), (name, results)
            if delivered:
                assert len(results[0][0]['posted']) == 1 and results[1][0]['posted'] == []
                assert results[0][1] == results[1][1] and len(results[0][1]['sent']) == 1
                assert results[0][2] == results[1][2] == 0o600
            elif name == 'failed':
                assert all(r[0]['result']['failed'] == 1 and len(r[0]['posted']) == 1 and not (r[1] or {}).get('sent') for r in results), results
            else:
                assert all(r[0]['posted'] == [] and r[1] is None for r in results), (name, results)
            hub.close()
    return {'cases': len(cases), 'passes_each': 2, 'passed': len(cases), 'external_requests': 0}
if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--reference', type=Path, required=True)
    parser.add_argument('--rust', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    result = run(args.reference.resolve(), args.rust.resolve())
    args.out.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
