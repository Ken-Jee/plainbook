from datetime import date, timedelta
import json
import os
from pathlib import Path
import random
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request


def run(binary, mode='all'):
    if mode == 'all':
        run(binary, 'checking')
        run(binary, 'detected')
    rng = random.Random(8302)
    with tempfile.TemporaryDirectory(prefix='bill-completeness-') as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(root/'hub'), MONEYHUB_BANK_DB=str(root/'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_TODAY='2030-06-15', MONEYHUB_NOTIFIER='none')
        subprocess.run([binary, 'fixture', env['MONEYHUB_BANK_DB'], '--as-of', '2030-06-15'], env=env, check=True, stdout=subprocess.DEVNULL)
        with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
            if mode != 'detected':
                db.execute('DELETE FROM transactions')
            if mode == 'checking':
                db.execute("INSERT INTO accounts(account_id,item_id,name,type,subtype,updated_at) SELECT 'synthetic-checking-gap',item_id,'Synthetic missing checking','depository','checking','2030-06-15T12:00:00Z' FROM accounts LIMIT 1")
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'

        def api(method, path, body=None, status=200):
            req = urllib.request.Request(base+path, method=method, headers={'Content-Type': 'application/json', 'Origin': base}, data=None if body is None else json.dumps(body).encode())
            try:
                res = urllib.request.urlopen(req, timeout=20)
            except urllib.error.HTTPError as error:
                res = error
            with res:
                data = json.load(res)
                assert res.code == status, (method, path, res.code, data)
                return data

        def start():
            log = (root/'server.log').open('a')
            p = subprocess.Popen([binary, 'serve', '--bind', '127.0.0.1', '--port', str(port)], env=env, stdout=log, stderr=log)
            log.close()
            for _ in range(100):
                try:
                    api('GET', '/api/recurring')
                    return p
                except OSError:
                    time.sleep(.1)
            p.terminate()
            p.wait(timeout=10)
            raise AssertionError('server did not start')

        process = start()
        try:
            if mode == 'detected':
                before = api('GET', '/api/recurring')['summary']
                expected = (before['bills_monthly_cents'], before['bills_yearly_cents'])
                assert all(isinstance(n, int) and n > 0 for n in expected), 'exercise a populated bank-detected subtotal'
                bill = api('POST', '/api/bills', dict(label='Unlinked missing obligation zeta', amount_cents=None, due_day=17), 201)
                recurring = api('GET', '/api/recurring')
                assert not next(b for b in recurring['bills'] if b['id'] == bill['id'])['matched']
                assert recurring['summary']['unknown_bills_count'] == before['unknown_bills_count'] + 1
                assert (recurring['summary']['bills_monthly_cents'], recurring['summary']['bills_yearly_cents']) == expected, 'unknown added bill cannot withhold known bank-detected amounts'
                api('DELETE', f'/api/bills/{bill["id"]}')
                assert api('GET', '/api/recurring')['summary'] == before
                print('PASS populated bank-detected totals survive adding and removing an unpriced bill')
                return
            if mode == 'checking':
                api('POST', '/api/pay-series', dict(label='Known paycheck', cadence='monthly', anchor_date='2030-06-22', amount_cents=100000), 201)
                api('POST', '/api/bills', dict(label='Known obligation', amount_cents=525, due_day=16), 201)

                def missing_balance():
                    home = api('GET', '/api/home')
                    safe, plan = home['safe'], api('GET', '/api/planner')
                    assert safe['unknown_bills_count'] == 0 and safe['complete'] is False
                    assert safe['excluded_account_ids'] == ['synthetic-checking-gap']
                    assert safe['bills_cents'] == 525 and safe['known_safe_cents'] == safe['available_cents'] - 525
                    assert plan['current']['complete'] is False
                    assert plan['current']['excluded_account_ids'] == safe['excluded_account_ids']
                    assert plan['columns'] and all(c['complete'] is False and c['left_cents'] is None and c['carry_complete'] is False for c in plan['columns'])
                    assert plan['suggestion'] is None
                    assert home['tomorrow']['cash_after_cents'] is None
                    assert not any(i['kind'] == 'cash' for i in api('GET', '/api/insights'))
                    return safe, plan

                before = missing_balance()
                process.terminate()
                process.wait(timeout=10)
                process = start()
                assert missing_balance() == before, 'missing balance withholding and its cause survive restart'
                process.terminate()
                process.wait(timeout=10)
                with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                    db.execute("INSERT INTO balances(account_id,fetched_at,current_cents,available_cents,currency) VALUES('synthetic-checking-gap','2030-06-15T12:00:00Z',10000,10000,'USD')")
                process = start()
                safe, plan = api('GET', '/api/home')['safe'], api('GET', '/api/planner')
                assert safe['complete'] is True and safe['excluded_account_ids'] == []
                assert safe['safe_cents'] == safe['available_cents'] - 525
                assert all(c['complete'] is True and isinstance(c['left_cents'], int) for c in plan['columns'])
                assert any(i['kind'] == 'cash' for i in api('GET', '/api/insights'))
                print('PASS missing checking balance withholds safe-derived claims; cause survives restart; complete balances restore values')
                return
            detected_baseline = api('GET', '/api/recurring')['summary']
            if mode in ('all', 'legacy'):
                known = [api('POST', '/api/bills', dict(label=f'Legacy known {n}', amount_cents=amount, due_day=17, **(dict(kind='bill', cadence='monthly', next_date='2030-06-17') if n == 3 else {})), 201) for n, amount in enumerate([0, 29, 525, 525])]
                summary = api('GET', '/api/recurring')['summary']
                assert (summary['bills_monthly_cents'], summary['bills_yearly_cents']) == (detected_baseline['bills_monthly_cents'], detected_baseline['bills_yearly_cents']), 'known listed bills preserve legacy detected-bill totals'
                assert summary['manual_monthly_cents'] == 1079, 'known manual subtotal remains exact'
                for b in known:
                    api('DELETE', f'/api/bills/{b["id"]}')
                print('PASS legacy all-known detected-bill summary:', summary['bills_monthly_cents'], summary['bills_yearly_cents'], summary['manual_monthly_cents'])
                if mode == 'legacy':
                    return
            if mode in ('all', 'precision', 'negative'):
                bill = api('POST', '/api/bills', dict(label='Precision bill', amount_cents=525, due_day=20), 201)
                if mode == 'negative':
                    for amount in [-29, 0, 29, 525, None]:
                        assert api('PATCH', f'/api/bills/{bill["id"]}', dict(amount_cents=amount))['amount_cents'] == amount
                        if amount == -29:
                            rec = api('GET', '/api/recurring')
                            assert [r['amount_cents'] for r in rec['upcoming'] if r.get('bill_id') == bill['id']] == [-29]
                            safe = api('GET', '/api/home')['safe']
                            assert safe['bills_cents'] == -29 and safe['safe_cents'] == safe['available_cents'] + 29, 'preserve inherited signed bill arithmetic'
                    print('PASS preserved negative whole-cent API round trip and signed arithmetic')
                    return
                for invalid in [525.5, -525.5, 1e30, 9223372036854775808, '525.5', 'NaN', 'Infinity', 'bad', float('inf'), float('nan'), True, [], {}]:
                    before = api('GET', '/api/recurring')['bills']
                    for method, path in [('POST', '/api/bills'), ('PATCH', f'/api/bills/{bill["id"]}')]:
                        api(method, path, dict(label='Invalid bill', amount_cents=invalid), 400)
                        assert api('GET', '/api/recurring')['bills'] == before, 'rejected cents must not write'
                for amount in [0, 29, 525, None]:
                    saved = api('PATCH', f'/api/bills/{bill["id"]}', dict(amount_cents=amount))
                    assert saved['amount_cents'] == amount
                api('DELETE', f'/api/bills/{bill["id"]}')
            if mode in ('all', 'schedule'):
                api('POST', '/api/pay-series', dict(label='Generated paycheck', cadence='monthly', anchor_date='2030-06-22', amount_cents=100000), 201)
                expected = {}
                manual_ids = set()
                for case in range(18):
                    amount = [None, 0, rng.randrange(1, 9000)][case % 3]
                    stamp = (date(2030, 6, 16) + timedelta(days=case % 5)).isoformat()
                    body = dict(label=f'Generated schedule {case}', amount_cents=amount, due_day=int(stamp[-2:]))
                    if case % 2:
                        body.update(kind='subscription', cadence='monthly', trial=True, trial_ends_on=stamp, next_date=stamp)
                    saved = api('POST', '/api/bills', body, 201)
                    expected[saved['id']] = (amount, stamp)
                    if case % 2 == 0:
                        manual_ids.add(saved['id'])

                def snapshot():
                    rec = api('GET', '/api/recurring')
                    for bid, (amount, stamp) in expected.items():
                        upcoming = [r for r in rec['upcoming'] if r.get('bill_id') == bid]
                        assert len(upcoming) == 1 and upcoming[0]['amount_cents'] == amount, ('upcoming retains zero/null', bid, upcoming)
                        rows = [r for r in rec['calendar']['occurrences'] if r.get('key') == f'bill:{bid}' and r['date'] == stamp]
                        assert len(rows) == 1 and rows[0]['amount_cents'] == amount, ('no dropped scheduled row', bid, rows)
                    plan = api('GET', '/api/planner')
                    rows = plan['current']['bills'] + [r for c in plan['columns'] for r in c['bills']]
                    for bid, (amount, stamp) in expected.items():
                        found = [r for r in rows if r['key'] == f'bill:{bid}' and r['date'] == stamp]
                        assert len(found) == 1 and found[0]['amount_cents'] == amount, ('planner retains exactly once', bid, found)
                    for col in [plan['current'], *plan['columns']]:
                        amounts = [r['amount_cents'] for r in col['bills']]
                        assert col['bills_cents'] == sum(n for n in amounts if n is not None), 'known subtotal reconciles to cents'
                        assert col['unknown_bills_count'] == amounts.count(None), 'unknown count reconciles'
                        if None in amounts:
                            assert col['complete'] is False, 'unknown amounts cannot be complete'
                    safe = api('GET', '/api/home')['safe']
                    if safe['unknown_bills_count']:
                        assert safe['complete'] is False and safe['safe_cents'] is None, 'unknown bill prices make safe to spend unavailable'
                        assert not any(i['kind'] == 'cash' for i in api('GET', '/api/insights')), 'no numeric safe insight from an incomplete subtotal'
                    unknown_bills = sum(amount is None for bid, (amount, _) in expected.items() if bid in manual_ids)
                    assert rec['summary']['unknown_bills_count'] == unknown_bills
                    assert (rec['summary']['bills_monthly_cents'], rec['summary']['bills_yearly_cents']) == (detected_baseline['bills_monthly_cents'], detected_baseline['bills_yearly_cents']), 'added bills do not alter the exact bank-detected subtotal, even when their amounts are unknown'
                    assert rec['summary']['complete'] is False and rec['summary']['unknown_subs_count'] == 3
                    assert api('GET', '/api/subscriptions')['summary']['unknown_count'] == 3
                    for bid, (amount, stamp) in expected.items():
                        limit = min(rec['calendar']['horizon'], '2030-09-30')
                        wanted = [f'2030-{month:02d}-{stamp[-2:]}' for month in range(6, 10) if stamp <= f'2030-{month:02d}-{stamp[-2:]}' <= limit]
                        found = sorted((r['date'], r['amount_cents']) for r in rec['calendar']['occurrences'] if r.get('key') == f'bill:{bid}' and r['date'] <= limit)
                        assert found == [(d, amount) for d in wanted], ('every monthly occurrence exactly once', bid, found, wanted)
                    return rec['calendar'], rows

                before = snapshot()
                process.terminate()
                process.wait(timeout=10)
                process = start()
                assert snapshot() == before, 'restart cannot duplicate or drop schedules'
                bid = next(iter(expected))
                for amount in [0, 29, None, 525]:
                    api('PATCH', f'/api/bills/{bid}', dict(amount_cents=amount))
                    expected[bid] = (amount, expected[bid][1])
                    snapshot()
                bid = next(b for b, (amount, _) in expected.items() if amount is None)
                baseline = api('GET', '/api/recurring')['calendar']['occurrences']
                api('PATCH', f'/api/bills/{bid}', dict(active=False))
                inactive = api('GET', '/api/recurring')
                assert not any(r.get('bill_id') == bid for r in inactive['upcoming'])
                assert inactive['calendar']['occurrences'] == [r for r in baseline if r.get('key') != f'bill:{bid}'], 'inactive scheduled rows leave other dates and recorded rows unchanged'
                api('PATCH', f'/api/bills/{bid}', dict(active=True))
                assert api('GET', '/api/recurring')['calendar']['occurrences'] == baseline, 'reactivation restores every month once'
                api('PATCH', f'/api/bills/{bid}', dict(paid_from='elsewhere'))
                plan = api('GET', '/api/planner')
                assert not any(r['key'] == f'bill:{bid}' for r in plan['current']['bills'] + [r for c in plan['columns'] for r in c['bills']]), 'paid-elsewhere opt-out is excluded from checking planner'
                elsewhere = api('GET', '/api/recurring')['calendar']['occurrences']
                expected_elsewhere = [dict(r, checking=False) if r['key'] == f'bill:{bid}' else r for r in baseline]
                assert elsewhere == expected_elsewhere, 'opt-out changes only its proved checking metadata'
                assert len(elsewhere) == len(baseline), 'opt-out retains every calendar row'
                assert [(r['key'], r['date'], r['orig_date'], r['amount_cents']) for r in elsewhere] == [(r['key'], r['date'], r['orig_date'], r['amount_cents']) for r in baseline], 'opt-out preserves exact identities, dates and cents'
                assert all(r['checking'] is True for r in baseline if r['key'] == f'bill:{bid}')
                assert all(r['checking'] is False for r in elsewhere if r['key'] == f'bill:{bid}')
                api('PATCH', f'/api/bills/{bid}', dict(paid_from=None))
                snapshot()
            print('PASS nullable scheduled money properties:', mode)
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__ == '__main__':
    run(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else 'all')
