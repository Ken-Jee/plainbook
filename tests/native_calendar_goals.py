import calendar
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
from urllib.parse import quote


def run(binary):
    rng = random.Random(73919)
    with tempfile.TemporaryDirectory(prefix='calendar-goals-') as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(root/'hub'), MONEYHUB_BANK_DB=str(root/'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_TODAY='2030-06-15', MONEYHUB_NOTIFIER='none')
        subprocess.run([binary, 'fixture', env['MONEYHUB_BANK_DB'], '--as-of', '2030-06-15'], env=env, check=True, stdout=subprocess.DEVNULL)
        members = {}
        with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
            account, item = db.execute('SELECT account_id,item_id FROM transactions LIMIT 1').fetchone()
            for case in range(9):
                name = f'Membership merchant {case}'
                plans = [(3, 1299)] if case % 3 == 0 else [(3, 1299), (17, 2499)] if case % 3 == 1 else [(3, None)]
                expected = []
                for plan, (day, amount) in enumerate(plans):
                    for month in range(1, 7):
                        if month == 6 and day > 15:
                            continue
                        cents = amount or (7000 + month * 500)
                        stamp = f'2030-{month:02d}-{day:02d}'
                        tid = f'member-{case}-{plan}-{month}'
                        expected.append((tid, stamp, cents))
                rows = expected + ([(f'oneoff-{case}-{n}', stamp, cents) for n, (stamp, cents) in enumerate([('2030-02-20', 5900), ('2030-04-11', 7500), ('2030-05-27', 8900)])] if case % 3 != 2 else [])
                for tid, stamp, cents in rows:
                    db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,authorized_date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,payment_channel,updated_at) VALUES(?,?,?,?,?,?,'USD',?,?,0,'ENTERTAINMENT','ENTERTAINMENT_TV_AND_MOVIES','online','2030-06-15T12:00:00Z')", (tid, account, item, stamp, stamp, cents, name, name))
                db.execute("INSERT INTO transactions SELECT transaction_id || '-pending',account_id,item_id,date,authorized_date,amount_cents,currency,name,merchant_name,1,NULL,category_primary,category_detailed,payment_channel,updated_at FROM transactions WHERE transaction_id=?", (expected[-1][0],))
                db.execute("UPDATE transactions SET pending_transaction_id=transaction_id || '-pending' WHERE transaction_id=?", (expected[-1][0],))
                db.execute("INSERT INTO transactions SELECT transaction_id || '-refund',account_id,item_id,'2030-06-10','2030-06-10',-amount_cents,currency,name,merchant_name,0,NULL,category_primary,category_detailed,payment_channel,updated_at FROM transactions WHERE transaction_id=?", (expected[-1][0],))
                members[name.lower()] = sorted(expected)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'

        def api(method, path, body=None, status=200, token=None):
            headers = {'Content-Type': 'application/json', 'Origin': base}
            if token:
                headers['Authorization'] = 'Bearer '+token
            request = urllib.request.Request(base+path, method=method, data=json.dumps(body).encode() if body is not None else None, headers=headers)
            try:
                response = urllib.request.urlopen(request)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                result = json.load(response)
                assert response.code == status, (method, path, response.code, result)
                return result

        def start():
            with (root/'server.log').open('a') as log:
                process = subprocess.Popen([binary, 'serve', '--bind', '127.0.0.1', '--port', str(port)], env=env, stdout=log, stderr=log)
            for _ in range(100):
                try:
                    api('GET', '/api/goals')
                    return process
                except OSError:
                    time.sleep(.1)
            process.terminate()
            process.wait(timeout=10)
            raise AssertionError((root/'server.log').read_text())

        process = start()
        try:
            original = api('GET', '/api/recurring')['calendar']
            for merchant, expected in members.items():
                observed = sorted((r['txn_id'], r['date'], r['amount_cents']) for r in original['occurrences'] if r.get('actual') and r['key'].startswith(merchant+'|'))
                assert observed == expected, (merchant, 'exact detector members only', observed, expected)
            tid, _, amount = members['membership merchant 0'][0]
            category = api('GET', '/api/transactions/'+tid)['category']
            split = api('POST', '/api/feedback', dict(target='txn', id=tid, action='split', parts=[dict(category=category, amount_cents=500), dict(category=category, amount_cents=amount-500)]), status=201)
            assert api('GET', '/api/recurring')['calendar'] == original, 'splitting a member preserves its whole charge exactly once'
            api('POST', f'/api/feedback/{split["id"]}/undo')
            assert api('GET', '/api/recurring')['calendar'] == original
            assert any(r.get('actual') for r in original['occurrences']), 'recorded recurring history must remain reachable'
            actual_ids = [r['txn_id'] for r in original['occurrences'] if r.get('actual')]
            assert len(actual_ids) == len(set(actual_ids)), 'split and pending history counted once'
            history = [r for r in original['occurrences'] if r.get('actual')]
            history_keys = sorted({r['key'] for r in history if r['kind'] != 'pay'})
            for key in history_keys[:4]:
                for status in ['notbill', 'keep', 'cancelled', 'dismiss', '']:
                    api('PATCH', '/api/recurring/'+quote(key, safe=''), dict(status=status))
                    observed_history = [r for r in api('GET', '/api/recurring')['calendar']['occurrences'] if r.get('actual')]
                    expected_history = [r for r in history if status not in ['notbill', 'dismiss'] or r['key'] != key]
                    assert observed_history == expected_history, (key, status, 'recorded membership must follow not-a-bill classification without hiding cancelled history')
            assert api('GET', '/api/recurring')['calendar']['occurrences'] == original['occurrences']
            pay = next(r for r in api('GET', '/api/planner')['pay'] if r['source'] == 'detected' and r['active'])
            api('POST', '/api/pay-series', dict(series_key=pay['key'], active=False), status=201)
            off = api('GET', '/api/recurring')['calendar']['occurrences']
            expected_off = [r for r in original['occurrences'] if r['key'] != pay['key']]
            money_rows = lambda rows: [(r['key'], r['date'], r['amount_cents'], r['kind'], r.get('actual'), r.get('txn_id')) for r in rows]
            assert money_rows(off) == money_rows(expected_off), ('explicit pay opt-out', pay['key'])
            process.terminate()
            process.wait(timeout=10)
            env['MONEYHUB_TODAY'] = '2032-06-15'
            process = start()
            later = api('GET', '/api/recurring')['calendar']['occurrences']
            assert not [r for r in later if r['key'] == pay['key']], 'explicit pay opt-out persists when the detected stream ages out'
            assert money_rows([r for r in later if r.get('actual')]) == money_rows([r for r in expected_off if r.get('actual')]), 'unrelated recorded history remains complete'
            process.terminate()
            process.wait(timeout=10)
            env['MONEYHUB_TODAY'] = '2030-06-15'
            process = start()
            api('POST', '/api/pay-series', dict(series_key=pay['key'], active=True), status=201)
            assert api('GET', '/api/recurring')['calendar']['occurrences'] == original['occurrences']
            generated = {}
            for case in range(24):
                cadence = ['weekly', 'biweekly', 'monthly', 'quarterly', 'yearly'][case % 5]
                amount = rng.randrange(1, 999999)
                anchor = date(2030, 7, [29, 30, 31][case % 3])
                bill = api('POST', '/api/bills', dict(label=f'Synthetic calendar {case}', kind='bill', cadence=cadence, next_date=anchor.isoformat(), amount_cents=amount), status=201)
                generated[f'bill:{bill["id"]}'] = (anchor, cadence, amount)
            assert set(generated) <= {f'bill:{b["id"]}' for b in api('GET', '/api/recurring')['bills'] if not b['matched']}, 'generated standalone schedules must remain unmatched to merchant fixtures'
            current = api('GET', '/api/recurring')['calendar']
            horizon = date.fromisoformat(current['horizon'])
            expected = {}
            for key, (anchor, cadence, amount) in generated.items():
                day = anchor
                while day <= horizon:
                    expected[(key, day.isoformat())] = amount
                    if cadence in ['weekly', 'biweekly']:
                        day += timedelta(days=7 if cadence == 'weekly' else 14)
                    else:
                        months = {'monthly': 1, 'quarterly': 3, 'yearly': 12}[cadence]
                        serial = day.year*12+day.month-1+months
                        year, month = serial//12, serial % 12+1
                        day = date(year, month, min(anchor.day, calendar.monthrange(year, month)[1]))
            observed = {(r['key'], r['date']): r['amount_cents'] for r in current['occurrences'] if r['key'] in generated}
            assert observed == expected, (observed, expected)
            assert len(observed) == sum(r['key'] in generated for r in current['occurrences']), 'no double count'
            assert sum(t['count'] for t in current['days'].values()) == len(current['occurrences']), 'no dropped row'
            for day, total in current['days'].items():
                rows = [r for r in current['occurrences'] if r['date'] == day]
                for pay, field in [(False, 'charges_cents'), (True, 'pay_cents')]:
                    amounts = [r['amount_cents'] for r in rows if (r['kind'] == 'pay') == pay]
                    assert total[field] == (None if None in amounts else sum(amounts)), (day, field)
            assert [r for r in current['occurrences'] if r['key'] not in generated] == original['occurrences']
            before_accounts = api('GET', '/api/accounts')
            ids = []
            for case in range(18):
                saved, target, amount = rng.randrange(100000), rng.randrange(1, 100000), rng.randrange(1, 10000)
                cadence = ['weekly', 'biweekly', 'monthly'][case % 3]
                goal = api('POST', '/api/goals', dict(name=f'Synthetic goal {case}', target_cents=target, saved_cents=saved, contribution_cents=amount, contribution_cadence=cadence, contribution_date='2030-05-31'), status=201)
                ids.append(goal['id'])
                assert goal['current_cents'] == saved and goal['target_cents'] == target
                assert goal['software_only'] and goal['next_contribution_date'] == {'weekly': '2030-06-21', 'biweekly': '2030-06-28', 'monthly': '2030-06-30'}[cadence]
                for bad in [dict(contribution_cents=-1), dict(contribution_cents=1.5), dict(contribution_cents=True), dict(target_cents='100'), dict(saved_cents=None), dict(contribution_cadence='daily'), dict(contribution_date='2030-02-30'), dict(contribution_date=None), dict(saved_cents=-1)]:
                    api('PATCH', f'/api/goals/{goal["id"]}', bad, status=400)
                    assert next(g for g in api('GET', '/api/goals') if g['id'] == goal['id']) == goal
                updated = api('PATCH', f'/api/goals/{goal["id"]}', dict(saved_cents=saved+amount))
                assert updated['current_cents'] == saved+amount and updated['contribution_cents'] == amount
                done = api('PATCH', f'/api/goals/{goal["id"]}', dict(done=True))
                assert done['next_contribution_date'] is None and done['timing'] is None
                api('PATCH', f'/api/goals/{goal["id"]}', dict(done=False))
            assert api('GET', '/api/accounts') == before_accounts, 'plans never move money'
            restricted = api('POST', '/api/agents/tokens', dict(label='Synthetic calendar scope', scopes=[dict(data_type='transactions', mode='read')]), status=201)['token']
            denied = api('POST', '/mcp', dict(jsonrpc='2.0', id=1, method='tools/call', params=dict(name='list_bills', arguments={})), token=restricted)
            assert denied['result']['isError'], 'ungranted bills stay private'
            allowed = api('POST', '/api/agents/tokens', dict(label='Synthetic date-scoped bills', scopes=[dict(data_type='bills', mode='read', date_from='2030-08-01')]), status=201)['token']
            reply = api('POST', '/mcp', dict(jsonrpc='2.0', id=2, method='tools/call', params=dict(name='list_bills', arguments={})), token=allowed)
            assert not reply['result']['isError']
            payload = json.loads(reply['result']['content'][0]['text'])
            assert payload['result']['bills'] == [], 'bills outside the date grant stay private'
            future = api('POST', '/api/goals', dict(name='Synthetic future plan', target_cents=10000, contribution_cents=123, contribution_cadence='weekly', contribution_date='2031-01-01'), status=201)
            ids.append(future['id'])
            assert future['next_contribution_date'] == '2031-01-01', 'never recommend before the start'
            series = next(r for r in api('GET', '/api/recurring')['series'] if r['active'] and r['kind'] == 'subscription')
            path = '/api/recurring/'+quote(series['series_key'], safe='')
            before = api('GET', '/api/recurring')['calendar']
            api('PATCH', path, dict(status='cancel'))
            assert api('GET', '/api/recurring')['calendar'] == before, 'intent does not cancel a subscription'
            action = api('POST', '/api/feedback', dict(target='series', id=series['series_key'], action='cancelled'), status=201)
            assert not [r for r in api('GET', '/api/recurring')['calendar']['occurrences'] if r['key'] == series['series_key'] and not r.get('actual')]
            api('POST', f'/api/feedback/{action["id"]}/undo')
            assert api('GET', '/api/recurring')['calendar'] == before
            trial = api('POST', '/api/bills', dict(label='Synthetic trial plan', kind='subscription', cadence='monthly', amount_cents=999, trial=True, trial_ends_on='2030-06-18'), status=201)
            tid = trial['id']
            trials = api('GET', '/api/trials')
            action = api('POST', f'/api/trials/{tid}', dict(action='cancelled'))
            api('POST', f'/api/trials/{tid}/undo')
            assert api('GET', '/api/trials') == trials
            assert action['id']
            before_intent = api('GET', '/api/recurring')['calendar']
            api('PATCH', f'/api/bills/{tid}', dict(cancel_intent=True))
            flagged = api('GET', '/api/recurring')
            assert next(k for k in flagged['keyed'] if k['bill_id'] == tid)['cancel_intent']
            assert flagged['calendar'] == before_intent
            api('PATCH', f'/api/bills/{tid}', dict(cancel_intent='yes'), status=400)
            api('PATCH', f'/api/bills/{tid}', dict(cancel_intent=False))
            expired = api('POST', '/api/bills', dict(label='Synthetic ended trial', kind='subscription', cadence='monthly', amount_cents=1234, trial=True, trial_ends_on='2030-06-14'), status=201)
            assert next(t for t in api('GET', '/api/trials')['trials'] if t['id'] == expired['id'])['phase'] == 'converted'
            api('POST', f'/api/trials/{expired["id"]}', dict(action='keep'))
            assert next(t for t in api('GET', '/api/trials')['trials'] if t['id'] == expired['id'])['trial_state'] == 'converted'
            api('POST', f'/api/trials/{expired["id"]}/undo')
            goals = api('GET', '/api/goals')
            process.terminate()
            process.wait(timeout=10)
            process = start()
            assert api('GET', '/api/goals') == goals, 'restart preserves plans and progress'
            assert api('GET', '/api/recurring')['calendar']['occurrences']
            for gid in ids:
                api('DELETE', f'/api/goals/{gid}')
            assert not [g for g in api('GET', '/api/goals') if g.get('id') in ids]
            api('PATCH', '/api/goals/999999', dict(name='Missing'), status=404)
            baseline_pay = sorted((r['txn_id'], r['date'], r['amount_cents']) for r in api('GET', '/api/recurring')['calendar']['occurrences'] if r.get('actual') and r['kind'] == 'pay' and r['date'] < '2030-04-01')
            process.terminate()
            process.wait(timeout=10)
            income_members = {}
            with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                for case, merchant in enumerate(['Quillfeather', 'Larkspur', 'Bellflower']):
                    cents = rng.randint(15000, 35000)
                    income_members[merchant.lower()] = []
                    for month in range(1, 6 if case != 1 else 4):
                        stamp = f'2030-{month:02d}-18'
                        tid = f'additional-income-{case}-{month}'
                        income_members[merchant.lower()].append((tid, stamp, cents))
                        db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,authorized_date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,payment_channel,updated_at) VALUES(?,?,?,?,?,?,'USD',?,?,0,'INCOME','INCOME_OTHER_INCOME','online','2030-06-15T12:00:00Z')", (tid, account, item, stamp, stamp, -cents, merchant, merchant))
            process = start()
            closed = sorted(baseline_pay + [r for rows in income_members.values() for r in rows if r[1] < '2030-04-01'])
            def recorded_pay():
                return sorted((r['txn_id'], r['date'], r['amount_cents']) for r in api('GET', '/api/recurring')['calendar']['occurrences'] if r.get('actual') and r['kind'] == 'pay' and r['date'] < '2030-04-01')
            assert recorded_pay() == closed, 'all recorded income appears even when not selected for forecasting'
            for as_of in ['2030-03-31', '2032-06-15', '2030-06-15']:
                process.terminate()
                process.wait(timeout=10)
                env['MONEYHUB_TODAY'] = as_of
                process = start()
                assert recorded_pay() == closed, ('closed-period recorded pay is stable as income streams age', as_of)
            plan = api('GET', '/api/planner')
            main = next(p for p in plan['pay'] if p['active'] and p['source'] == 'detected')
            side = next(p for p in plan['pay'] if p['key'].startswith('quillfeather|'))
            main_ids = {r['txn_id'] for r in api('GET', '/api/recurring')['calendar']['occurrences'] if r.get('actual') and r['key'] == main['key']}
            goal = api('POST', '/api/goals', dict(name='Synthetic income timing', target_cents=100000), status=201)
            def timing():
                return next(g for g in api('GET', '/api/goals') if g.get('id') == goal['id'])['timing']
            assert timing()['date'] == main['next'], 'inactive earlier secondary income cannot determine goal timing'
            api('POST', '/api/pay-series', dict(series_key=main['key'], active=False), status=201)
            assert timing() is None or 'expected payday' not in timing()['basis'], 'opted-out income is never recommended'
            api('POST', '/api/pay-series', dict(series_key=side['key'], active=True), status=201)
            assert timing()['date'] == side['next'], 'explicitly selected secondary payday may guide a review'
            api('POST', '/api/pay-series', dict(series_key=side['key'], active=False), status=201)
            assert recorded_pay() == sorted(r for r in closed if r[0] not in main_ids and not r[0].startswith('additional-income-0-')), 'explicit opt-outs hide only their own recorded income'
            api('POST', '/api/pay-series', dict(series_key=side['key'], active=True), status=201)
            api('POST', '/api/pay-series', dict(series_key=main['key'], active=True), status=201)
            assert recorded_pay() == closed, 'restoring selections restores every recorded deposit exactly'
            api('DELETE', f'/api/goals/{goal["id"]}')
            print(f'PASS: 24 generated schedules / {len(expected)} dates; exact cents, no duplicate or dropped occurrence; 18 goal CRUD/restart plans; trial Undo; no bank writes')
        finally:
            process.terminate()
            process.wait(timeout=10)


if __name__ == '__main__':
    from native_bill_completeness import run as check_bill_completeness
    check_bill_completeness(sys.argv[1])
    run(sys.argv[1])
