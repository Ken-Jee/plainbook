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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone


def run(binary):
    binary = Path(binary).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tests.test_trials import check_background_notice
    check_background_notice([str(binary)])
    with tempfile.TemporaryDirectory(prefix='native-alerts-') as tmp:
        root = Path(tmp)
        env = {k:v for k,v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(root/'hub'), MONEYHUB_BANK_DB=str(root/'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_TODAY='2030-06-15', MONEYHUB_NOTIFIER='webhook', MONEYHUB_NOTIFY_WEBHOOK_URL='https://fake.example.test/alerts', MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1]/'moneyhub_oss/static'))
        subprocess.run([str(binary),'fixture',env['MONEYHUB_BANK_DB'],'--as-of','2030-06-15'],env=env,check=True,capture_output=True)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0)); port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'
        def api(method,path,body=None,status=200):
            req = urllib.request.Request(base+path,data=json.dumps(body).encode() if body is not None else None,method=method,headers={'Content-Type':'application/json','Origin':base})
            try:
                with urllib.request.urlopen(req) as response:
                    assert response.status == status
                    return json.load(response)
            except urllib.error.HTTPError as error:
                assert error.code == status, (error.code,error.read())
        with (root/'server.log').open('w') as log:
            proc = subprocess.Popen([str(binary),'serve','--bind','127.0.0.1','--port',str(port)],env=env,stdout=log,stderr=log)
        try:
            for _ in range(100):
                try:
                    accounts = api('GET','/api/accounts')['accounts']; break
                except OSError: time.sleep(.1)
            else: raise AssertionError('server startup')
            seconds = int(datetime(2030,6,15,18,tzinfo=timezone.utc).timestamp())
            def tick(operation='queue-only', threshold_error=False, **kwargs):
                reply = json.loads(subprocess.check_output([str(binary.with_name('notifier-pure'))],input=json.dumps({'operation':operation,'seconds':seconds,'offset':0,'status':200,**kwargs})+'\n',env=env,text=True))
                assert 'error' not in reply, reply
                assert bool((reply.get('queued') or {}).get('threshold_error')) == threshold_error, reply
                return reply
            initial = api('GET','/api/push')['prefs']
            split_categories = [row['category'] for row in api('GET','/api/plan')['unplanned'][:2]]
            assert all(initial[k] is False for k in ['low_balance','high_credit','large_charge','budget','safe'])
            for bad in [True,-1,1.5,'100',1000000000001]: api('PUT','/api/push/prefs',{'safe_cents':bad},400)
            for bad in [0,100,False]: api('PUT','/api/push/prefs',{'budget_percent':bad},400)
            api('PUT','/api/push/prefs',{'accounts':{'x':{'other':1}}},400)
            api('PUT','/api/push/prefs',{'bill':False,'recap':False,'unusual':False})
            assert tick()['queued']['queued'] == 0
            rng = random.Random(73191)
            cases = 0
            for kind,atype,field,valuefield in [('low_balance','depository','low_balance_cents','available_cents'),('high_credit','credit','high_credit_cents','current_cents')]:
                account = next(a for a in accounts if a['type'] == atype)
                value = account[valuefield]
                for delta in [1,0,-1]+[rng.choice([-1,0,1])*rng.randrange(1,10000) for _ in range(20)]:
                    limit = max(0,value+delta)
                    api('PUT','/api/push/prefs',{kind:False})
                    api('PUT','/api/push/prefs',{'low_balance':False,'high_credit':False,kind:True,'accounts':{account['account_id']:{field:limit}}})
                    expected = int(value <= limit if kind == 'low_balance' else value >= limit)
                    assert tick()['queued']['queued'] == expected, (kind,value,limit)
                    assert tick()['queued']['queued'] == 0
                    cases += 1
                limit = value
                api('PUT','/api/push/prefs',{'accounts':{account['account_id']:{field:limit+100}}})
                tick()
                api('PUT','/api/push/prefs',{'accounts':{account['account_id']:{field:limit}}})
                assert tick()['queued']['queued'] == 1
                assert tick()['queued']['queued'] == 0
                with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                    db.execute(f'UPDATE balances SET {valuefield}=? WHERE account_id=?', (value+1 if kind == 'low_balance' else value-1, account['account_id']))
                assert tick()['queued']['queued'] == 0
                with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                    db.execute(f'UPDATE balances SET {valuefield}=? WHERE account_id=?', (value,account['account_id']))
                assert tick()['queued']['queued'] == 1
                assert tick()['queued']['queued'] == 0
            api('PUT','/api/push/prefs',{'low_balance':False,'high_credit':False,'safe':True,'safe_cents':1000000000000,'names':False,'amounts':False})
            sent = tick('queue')
            assert len(sent['posted']) == 1, sent
            body = sent['posted'][0]['body']['body']
            assert body == 'A money update is ready. Open Plainbook to review it.', body
            assert sent['posted'][0]['body']['url'] == '#/home'
            history = api('GET','/api/push')['delivered']
            assert len(history) == 1 and history[0]['body'] == body and history[0]['url'] == '#/home'
            assert tick('queue')['posted'] == []
            # An alert that was delivered comes again when the balance recovers and then falls back.
            low = next(a for a in accounts if a['type'] == 'depository')
            api('PUT','/api/push/prefs',{'safe':False,'low_balance':True,'accounts':{low['account_id']:{'low_balance_cents':low['available_cents']}}})
            for above, alerts in [(0,1),(1,0),(0,1)]:
                with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                    db.execute('UPDATE balances SET available_cents=? WHERE account_id=?', (low['available_cents']+above,low['account_id']))
                assert len(tick('queue')['posted']) == alerts, (above,alerts)
            api('PUT','/api/push/prefs',{'low_balance':False})
            api('PUT','/api/push/prefs',{'safe':False,'large_charge':True,'large_charge_cents':0})
            charge = tick()
            assert charge['queued']['queued'] > 0, charge
            assert tick()['queued']['queued'] == 0
            api('PUT','/api/push/prefs',{'safe_cents':999999999999})
            assert tick()['queued']['queued'] == 0
            api('PUT','/api/push/prefs',{'large_charge':False,'safe':True,'safe_cents':1000000000000})
            with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                db.execute('DELETE FROM balances WHERE fetched_at < (SELECT MAX(b.fetched_at) FROM balances b WHERE b.account_id=balances.account_id)')
                db.execute("UPDATE balances SET fetched_at='2030-06-01T00:00:00Z'")
            assert tick()['queued']['queued'] == 0
            with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db: db.execute("UPDATE balances SET fetched_at='2030-06-15T12:00:00Z'")
            assert tick()['queued']['queued'] == 1
            assert tick()['queued']['queued'] == 0
            api('PUT','/api/push/prefs',{'safe':False})
            assert tick('queue')['posted'] == []
            account = next(a for a in accounts if a['type'] == 'depository')
            api('PUT','/api/push/prefs',{'safe':True})
            api('PUT','/api/account-classifications/'+account['account_id'],{'type':'unknown'})
            assert tick()['queued']['queued'] == 0
            api('PUT','/api/account-classifications/'+account['account_id'],{'type':'depository','subtype':account['subtype']})
            assert tick()['queued']['queued'] == 1
            api('PUT','/api/push/prefs',{'safe':False,'budget':True})
            category = next(row for row in api('GET','/api/plan')['unplanned'] if row['spent_cents'] > 100)
            spent = category['spent_cents']
            def budget(limit):
                api('PUT','/api/plan',{'category':category['category'],'amount_cents':limit,'rollover':False})
            budget(spent*2)
            assert tick()['queued']['queued'] == 0
            budget(spent+1)
            assert tick()['queued']['queued'] == 1
            assert tick()['queued']['queued'] == 0
            budget(spent)
            assert tick()['queued']['queued'] == 1
            assert tick()['queued']['queued'] == 0
            budget(spent*2)
            assert tick()['queued']['queued'] == 0
            budget(spent)
            assert tick()['queued']['queued'] == 2
            with sqlite3.connect(root/'hub/hub.sqlite') as db:
                titles = {t for (t,) in db.execute("SELECT title FROM push_events WHERE kind='budget'")}
            assert titles == {'Plan nearing its limit', 'Plan limit reached'}, titles
            api('DELETE','/api/plan/'+category['category'])
            assert tick('queue')['posted'] == []
            def bank(sql, args=()):
                with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db: db.execute(sql, args)
            def clear_events():
                with sqlite3.connect(root/'hub/hub.sqlite') as db:
                    db.execute("DELETE FROM push_events WHERE state != 'sent'")
                    db.execute("UPDATE push_events SET sent_at='2020-01-01T00:00:00Z' WHERE state='sent'")
            api('PUT','/api/push/prefs',{'budget':False,'safe':False,'large_charge':False,'names':True,'amounts':False})
            for failure in ['stale','null','classification']:
                clear_events()
                api('PUT','/api/push/prefs',{'low_balance':False})
                api('PUT','/api/push/prefs',{'low_balance':True,'accounts':{account['account_id']:{'low_balance_cents':1000000000000}}})
                assert tick()['queued']['queued'] == 1
                if failure == 'stale': bank("UPDATE balances SET fetched_at='2030-06-01T00:00:00Z'")
                if failure == 'null': bank('UPDATE balances SET available_cents=NULL,current_cents=NULL WHERE account_id=?',(account['account_id'],))
                if failure == 'classification': api('PUT','/api/account-classifications/'+account['account_id'],{'type':'unknown'})
                assert tick('queue')['posted'] == []
                bank('UPDATE items SET last_sync_ok=1')
                bank("UPDATE balances SET fetched_at='2030-06-15T12:00:00Z'")
                bank('UPDATE balances SET available_cents=?,current_cents=? WHERE account_id=?',(account['available_cents'],account['current_cents'],account['account_id']))
                api('PUT','/api/account-classifications/'+account['account_id'],{'type':'depository','subtype':account['subtype']})
                recovered = tick('queue')['posted']
                assert len(recovered) == 1, (failure,recovered)
                assert recovered[0]['body']['body'] == 'A money alert is ready. Open Plainbook to review it.'
                assert tick('queue')['posted'] == []
                bank('UPDATE items SET last_sync_ok=0'); tick()
                bank('UPDATE items SET last_sync_ok=1')
                assert tick('queue')['posted'] == [], 'already delivered must not replay'
            api('PUT','/api/push/prefs',{'low_balance':False,'large_charge':True,'large_charge_cents':10000})
            clear_events(); bank('DELETE FROM transactions')
            def charge(id, amount=10000, pending=0, primary='FOOD_AND_DRINK'):
                bank("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,updated_at) SELECT ?,account_id,item_id,'2030-06-15',?,'USD','Synthetic Charge','Synthetic Charge',?,?,?,'2030-06-15T12:00:00Z' FROM accounts WHERE account_id=?",(id,amount,pending,primary,primary+'_OTHER',account['account_id']))
            charge('pending',pending=1); charge('transfer',primary='TRANSFER_OUT'); charge('refund',amount=-20000); charge('below',amount=9999)
            assert tick()['queued']['queued'] == 0
            charge('exact')
            assert tick()['queued']['queued'] == 1
            api('PUT','/api/push/prefs',{'large_charge_cents':9000})
            assert tick()['queued']['queued'] == 1, 'newly qualified below charge only'
            bank("DELETE FROM transactions WHERE transaction_id='below'")
            api('PUT','/api/push/prefs',{'large_charge':False})
            api('PUT','/api/push/prefs',{'large_charge':True})
            assert len(tick('queue')['posted']) == 1
            api('PUT','/api/push/prefs',{'large_charge':False}); tick()
            api('PUT','/api/push/prefs',{'large_charge':True,'large_charge_cents':1})
            assert tick('queue')['posted'] == []
            clear_events(); charge('queued-toggle',amount=20000)
            assert tick()['queued']['queued'] == 1
            api('PUT','/api/push/prefs',{'large_charge':False})
            assert tick('queue')['posted'] == []
            api('PUT','/api/push/prefs',{'large_charge':True})
            assert len(tick('queue')['posted']) == 1
            assert tick('queue')['posted'] == []
            clear_events(); charge('queued-sync',amount=20000)
            assert tick()['queued']['queued'] == 1
            bank('UPDATE items SET last_sync_ok=0')
            assert len(tick('queue')['posted']) == 1, 'a posted charge from a fresh account stays true when a later sync fails'
            bank('UPDATE items SET last_sync_ok=1')
            assert tick('queue')['posted'] == []
            clear_events(); charge('split',amount=150000)
            cats = split_categories
            api('POST','/api/feedback',{'target':'txn','id':'split','action':'split','parts':[{'category':cats[0],'amount_cents':75000},{'category':cats[1],'amount_cents':75000}]},201)
            assert len(tick('queue')['posted']) == 1
            assert tick('queue')['posted'] == []
            clear_events(); charge('invalidated',amount=20000)
            assert tick()['queued']['queued'] == 1
            api('PUT','/api/push/prefs',{'large_charge_cents':30000})
            assert tick('queue')['posted'] == []
            api('PUT','/api/push/prefs',{'large_charge_cents':10000})
            assert len(tick('queue')['posted']) == 1
            api('PUT','/api/push/prefs',{'large_charge':False,'safe':True,'safe_cents':1000000000000})
            clear_events()
            safe_value=api('GET','/api/home')['safe']['safe_cents']
            for limit in [max(0,safe_value-1),max(0,safe_value),max(0,safe_value+1)]:
                api('PUT','/api/push/prefs',{'safe':False})
                api('PUT','/api/push/prefs',{'safe':True,'safe_cents':limit})
                assert tick()['queued']['queued'] == int(safe_value<=limit)
            api('PUT','/api/push/prefs',{'safe':False,'budget':True,'budget_percent':98})
            bank('DELETE FROM transactions')
            charge('budget-june',amount=10000)
            api('PATCH','/api/transactions/budget-june',{'category':category['category']})
            api('PUT','/api/plan',{'category':category['category'],'amount_cents':15000,'rollover':True})
            tick()
            env['MONEYHUB_TODAY']='2030-07-15'
            seconds = int(datetime(2030,7,15,18,tzinfo=timezone.utc).timestamp())
            bank("UPDATE balances SET fetched_at='2030-07-15T12:00:00Z'")
            charge('budget-july',amount=19700)
            bank("UPDATE transactions SET date='2030-07-15' WHERE transaction_id='budget-july'")
            api('PATCH','/api/transactions/budget-july',{'category':category['category']})
            assert tick()['queued']['queued'] == 1, '98% of planned 15000 + carried 5000, below 100%'
            assert tick()['queued']['queued'] == 0
            api('PUT','/api/push/prefs',{'budget_percent':99})
            assert tick()['queued']['queued'] == 0, 'carry must count in denominator'
            bank("UPDATE transactions SET amount_cents=20000 WHERE transaction_id='budget-july'")
            assert tick()['queued']['queued'] == 2
            bank('UPDATE items SET last_sync_ok=0')
            assert tick('queue')['posted'] == []
            bank('UPDATE items SET last_sync_ok=1')
            assert len(tick('queue')['posted']) == 2
            assert tick('queue')['posted'] == []
            env['MONEYHUB_TODAY']='2030-08-15'
            seconds = int(datetime(2030,8,15,18,tzinfo=timezone.utc).timestamp())
            bank("UPDATE balances SET fetched_at='2030-08-15T12:00:00Z'")
            bank("UPDATE transactions SET date='2030-08-15', amount_cents=100000 WHERE transaction_id='budget-july'")
            assert tick()['queued']['queued'] == 2, 'new month rearms budget'
            api('PUT','/api/push/prefs',{'budget':False,'safe':False,'high_credit':False})
            for kind, config, expected in [('safe',{'safe_cents':1000000000000},1),('high_credit',{'accounts':{next(a for a in accounts if a['type']=='credit')['account_id']:{'high_credit_cents':0}}},1)]:
                clear_events()
                api('PUT','/api/push/prefs',{kind:True,**config})
                assert tick()['queued']['queued'] == expected
                bank('UPDATE items SET last_sync_ok=0')
                own = kind == 'high_credit'  # needs only its own account's fresh balance
                assert len(tick('queue')['posted']) == (expected if own else 0)
                bank('UPDATE items SET last_sync_ok=1')
                assert len(tick('queue')['posted']) == (0 if own else expected)
                assert tick('queue')['posted'] == []
                api('PUT','/api/push/prefs',{kind:False})
            def hubsql(sql, args=()):
                with sqlite3.connect(root/'hub/hub.sqlite') as db:
                    return db.execute(sql,args).fetchall()
            terminal_cases = 0
            from tests.test_push import Rfc8291AndVapid as Keys
            for kind, config in [
                ('low_balance', {'accounts':{account['account_id']:{'low_balance_cents':1000000000000}}}),
                ('high_credit', {'accounts':{next(a for a in accounts if a['type']=='credit')['account_id']:{'high_credit_cents':0}}}),
                ('large_charge', {'large_charge_cents':1}),
                ('budget', {'budget_percent':98}),
                ('safe', {'safe_cents':1000000000000}),
            ]:
                for terminal in ['off-deliver','threshold-error','failed','expired','no-device']:
                    hubsql('DELETE FROM push_events')
                    hubsql("DELETE FROM settings WHERE key='push.crossings'")
                    api('PUT','/api/push/prefs',{k:False for k in ['low_balance','high_credit','large_charge','budget','safe']})
                    api('PUT','/api/push/prefs',{kind:True,**config})
                    queued_count = tick()['queued']['queued']
                    assert queued_count > 0, (kind, terminal)
                    keys = hubsql("SELECT key FROM push_events WHERE state='queued'")
                    other_sent = 0
                    if terminal in ['off-deliver','threshold-error']:
                        api('PUT','/api/push/prefs',{kind:False})
                        if terminal == 'threshold-error':
                            api('PUT','/api/push/prefs',{'unusual':True})
                            hubsql("CREATE TRIGGER threshold_fault BEFORE INSERT ON settings WHEN NEW.key='push.crossings' BEGIN SELECT RAISE(ABORT,'synthetic threshold failure'); END")
                            reply = tick('queue',threshold_error=True)
                            other_sent = len(reply['posted'])
                            assert other_sent > 0 and reply['queued']['queued'] == other_sent, reply
                            assert hubsql("SELECT DISTINCT kind FROM push_events WHERE state='sent'") == [('unusual',)]
                            hubsql('DROP TRIGGER threshold_fault')
                            api('PUT','/api/push/prefs',{'unusual':False})
                        else:
                            assert tick('deliver')['posted'] == []
                        api('PUT','/api/push/prefs',{kind:True})
                    elif terminal == 'failed':
                        for attempt in range(3):
                            hubsql("UPDATE push_events SET not_before=created_at WHERE state='queued'")
                            assert len(tick('deliver',status=503)['posted']) == queued_count
                        assert hubsql("SELECT DISTINCT state,attempts FROM push_events") == [('failed',3)]
                    elif terminal == 'expired':
                        hubsql("UPDATE push_events SET expires_at=?",(datetime.fromtimestamp(seconds-1,timezone.utc).isoformat(),))
                        assert tick('deliver')['posted'] == []
                        assert hubsql('SELECT DISTINCT state FROM push_events') == [('expired',)]
                    else:
                        env['MONEYHUB_NOTIFIER']='webpush'
                        assert tick('deliver',key=Keys.AS_PRIVATE)['push_posts'] == 0
                        assert hubsql('SELECT DISTINCT state FROM push_events') == [('no-device',)]
                        api('POST','/api/push/subscribe',{'subscription':{'endpoint':'https://web.push.apple.com/synthetic-device','keys':{'p256dh':Keys.UA_PUBLIC,'auth':Keys.AUTH}},'device':'Synthetic'})
                    delivery = {'key':Keys.AS_PRIVATE} if terminal == 'no-device' else {}
                    recovered = tick('queue',**delivery)
                    assert recovered['result']['sent'] == queued_count, (kind,terminal,recovered)
                    assert len(recovered['posted']) + recovered['push_posts'] == queued_count
                    repeat = tick('queue',**delivery)
                    assert repeat['posted'] == [] and repeat['push_posts'] == 0 and repeat['result']['sent'] == 0, (kind,terminal,'replay')
                    assert repeat['queued']['queued'] == 0 and api('GET','/api/push')['queued'] == 0, (kind,terminal,'queued replay behind cap')
                    env['MONEYHUB_NOTIFIER']='webhook'
                    hubsql('DELETE FROM push_subscriptions')
                    assert hubsql("SELECT count(*) FROM push_events WHERE state='sent'")[0][0] == queued_count + other_sent
                    assert api('GET','/api/push')['sent_today'] == queued_count + other_sent
                    assert all(hubsql('SELECT state FROM push_events WHERE key=?',key)[0][0] in ['off','failed','expired','no-device'] for key in keys)
                    terminal_cases += 1
            clear_events()
            hubsql("DELETE FROM settings WHERE key='push.crossings'")
            api('PUT','/api/push/prefs',{'safe':False,'low_balance':True,'accounts':{a['account_id']:{'low_balance_cents':1000000000000} for a in accounts if a['type']=='depository'}})
            first = tick('queue')
            assert len(first['posted']) == 2
            limits = api('GET','/api/push')['prefs']['accounts']
            limits[account['account_id']]['low_balance_cents'] -= 1
            api('PUT','/api/push/prefs',{'accounts':limits})
            assert len(tick('queue')['posted']) == 1
            assert tick('queue')['posted'] == []
            assert sorted(json.loads(hubsql("SELECT value FROM settings WHERE key='push.crossings'")[0][0])[f"low_balance:{a['account_id']}"]['n'] for a in accounts if a['type']=='depository') == [1,2]
            with ThreadPoolExecutor(max_workers=2) as pool:
                with sqlite3.connect(root/'hub/hub.sqlite') as db:
                    db.execute('BEGIN IMMEDIATE')
                    queued = pool.submit(tick)
                    saved = pool.submit(api,'PUT','/api/push/prefs',{'safe_cents':12345})
                    time.sleep(.2)
                    db.commit()
                queued.result(); saved.result()
            assert api('GET','/api/push')['prefs']['safe_cents'] == 12345
            states = json.loads(hubsql("SELECT value FROM settings WHERE key='push.crossings'")[0][0])
            assert all(states[f"low_balance:{a['account_id']}"]['active'] for a in accounts if a['type']=='depository')
            assert tick('queue')['posted'] == []
            print(json.dumps({'boundary_cases':cases,'terminal_recovery_cases':terminal_cases,'defaults_validation_dedupe_reset_stale_privacy':'PASS','network_calls':0}))
        finally:
            proc.terminate(); proc.wait(timeout=10)


if __name__ == '__main__': run(sys.argv[1])
