import csv
import io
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
import urllib.parse
import urllib.request


def run(binary):
    rng = random.Random(48271)
    with tempfile.TemporaryDirectory(prefix='transaction-paths-') as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(root/'hub'), MONEYHUB_BANK_DB=str(root/'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_TODAY='2030-06-15', MONEYHUB_NOTIFIER='none', MONEYHUB_RECEIPTS='1', MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1]/'moneyhub_oss/static'))
        subprocess.run([binary,'fixture',env['MONEYHUB_BANK_DB'],'--as-of','2030-06-15'],env=env,check=True,stdout=subprocess.DEVNULL)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'

        def request(method, path, body=None):
            req = urllib.request.Request(base+path,method=method,data=json.dumps(body).encode() if body is not None else None,headers={'Content-Type':'application/json','Origin':base})
            return urllib.request.urlopen(req)

        def api(method,path,body=None):
            with request(method,path,body) as response:
                return json.load(response)

        def start():
            with (root/'server.log').open('a') as log:
                proc = subprocess.Popen([binary,'serve','--bind','127.0.0.1','--port',str(port)],env=env,stdout=log,stderr=log)
            for _ in range(100):
                try:
                    api('GET','/api/accounts')
                    return proc
                except OSError:
                    time.sleep(.1)
            raise AssertionError((root/'server.log').read_text())

        plans = []
        variable_members = []
        with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
            aid, iid = db.execute("SELECT account_id,item_id FROM accounts WHERE account_id='acc_chk_synthetic'").fetchone()
            for case in range(6):
                merchant = f'Generated Plans {case}'
                amounts = [rng.randrange(900,1100), rng.randrange(4900,5100), rng.randrange(9900,10100)]
                for index, amount in enumerate(amounts):
                    for month in range(1,13):
                        year, mo = (2029,month+6) if month <= 6 else (2030,month-6)
                        ident = f'plan-{case}-{index}-{month}'
                        date = f'{year}-{mo:02d}-{5+index:02d}'
                        db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,authorized_date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,payment_channel,updated_at) VALUES(?,?,?,?,?,?,'USD',?,?,0,'ENTERTAINMENT','ENTERTAINMENT_TV_AND_MOVIES','online','2030-06-15T06:31:00+00:00')",
                                   (ident,aid,iid,date,date,amount,merchant,merchant))
                    plans.append((ident,amount))
            for month, amount in enumerate([7600,15200]+[rng.randrange(7600,15201) for _ in range(10)],1):
                year, mo = (2029,month+6) if month <= 6 else (2030,month-6)
                date = f'{year}-{mo:02d}-12'
                ident = f'variable-power-{month}'
                db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,authorized_date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,payment_channel,updated_at) VALUES(?,?,?,?,?,?,'USD','Synthetic Power Co','Synthetic Power Co',0,'RENT_AND_UTILITIES','RENT_AND_UTILITIES_GAS_AND_ELECTRICITY','online','2030-06-15T06:31:00+00:00')",(ident,aid,iid,date,date,amount))
                variable_members.append(ident)
        proc = start()
        try:
            variable_key = None
            for ident in variable_members:
                recurring = api('GET','/api/transactions/'+ident)['recurring']
                assert recurring and recurring['variable'] and not recurring.get('band'), (ident,recurring)
                variable_key = variable_key or recurring['series_key']
                assert recurring['series_key'] == variable_key
            plan_keys = set()
            for ident, amount in plans:
                recurring = api('GET','/api/transactions/'+ident)['recurring']
                assert recurring and recurring['typical_cents'] == amount, (ident,amount,recurring)
                plan_keys.add(recurring['series_key'])
                before = {r['series_key']:r.get('status') for r in api('GET','/api/recurring')['series']}
                feedback = api('POST','/api/feedback',{'target':'series','id':recurring['series_key'],'action':'cancelled'})['id']
                after = {r['series_key']:r.get('status') for r in api('GET','/api/recurring')['series']}
                assert after[recurring['series_key']] != before[recurring['series_key']]
                assert all(after[k] == v for k,v in before.items() if k != recurring['series_key'])
                api('POST',f'/api/feedback/{feedback}/undo')
                assert {r['series_key']:r.get('status') for r in api('GET','/api/recurring')['series']} == before
            assert len(plan_keys) == len(plans)
            proc.terminate(); proc.wait(timeout=10)
            with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
                db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,merchant_name,pending,category_primary,updated_at) VALUES('plan-unmatched',?,?,'2030-06-14',999999,'USD','Generated Plans 0','Generated Plans 0',0,'ENTERTAINMENT','2030-06-15')",(aid,iid))
            proc = start()
            assert api('GET','/api/transactions/plan-unmatched')['recurring'] is None
            original = api('GET','/api/transactions?limit=500')['items']
            target = next(t for t in original if t['spend'] and not t['pending'] and not t['split_of'] and abs(t['amount_cents']) > 10)
            tid = target['id']
            path = '/api/transactions/'+urllib.parse.quote(tid)
            merchant_count=api('GET',path)['merchant_stats']['count']
            recurring=api('GET',path)['recurring']
            assert recurring and recurring['series_key']
            series=next(s for s in api('GET','/api/recurring')['series'] if s['series_key']==recurring['series_key'])
            assert recurring['cadence']==series['cadence'] and recurring.get('status')==series.get('status')
            recurring_id=api('POST','/api/feedback',{'target':'series','id':recurring['series_key'],'action':'not_bill'})['id']
            assert api('GET',path)['recurring']['status']=='notbill'
            api('POST',f'/api/feedback/{recurring_id}/undo')
            assert api('GET',path)['recurring'].get('status')==recurring.get('status')
            # Undo never throws away a later edit made on another screen.
            other=next(t for t in original if t['spend'] and t['merchant_key']!=target['merchant_key'])
            merchant='/api/merchants/'+urllib.parse.quote(other['merchant_key'],safe='')
            refiled=api('POST','/api/feedback',{'target':'merchant','id':other['merchant_key'],'action':'category','category':'shopping.home'})['id']
            api('PATCH',merchant,{'label':'Renamed later'})
            try: api('POST',f'/api/feedback/{refiled}/undo'); raise SystemExit('undo replaced a later edit')
            except urllib.error.HTTPError as error: assert error.code==409,error.code
            assert api('GET','/api/transactions/'+urllib.parse.quote(other['id']))['merchant']=='Renamed later'
            cats = ['groceries','dining']
            assert set(cats) <= {r['id'] for r in api('GET','/api/taxonomy')['nodes']}
            fid = api('POST','/api/feedback',{'target':'txn','id':tid,'action':'tags','tags':['Travel','Café, "2029"','travel']})['id']
            assert api('GET',path)['tags'] == ['Travel','Café, "2029"']
            assert 'Travel' in api('GET','/api/transaction-tags')['tags']
            api('POST',f'/api/feedback/{fid}/undo')
            assert api('GET',path)['tags'] == []
            for case in range(24):
                tags = ['Travel',f'Case {case % 4}']
                api('PATCH',path,{'tags':tags})
                note = rng.choice(['=1+1','+SUM(1,2)','-1+2','@SUM(2)', '\t=1', '  =1', 'Café, "tea"\n日本語'])
                note_id = api('POST','/api/feedback',{'target':'txn','id':tid,'action':'note','note':note})['id']
                extra=[{'month':target['date'][:7]},{'from':target['date'],'to':target['date']},{'merchant':target['merchant_key']},{'category':target['category']},{'role':target['role']},{}][case%6]
                tagq = urllib.parse.urlencode({'tags':json.dumps(tags),'q':'Travel','account':target['account_id'],**extra})
                listed = api('GET','/api/transactions?'+tagq+'&limit=500')
                with request('GET','/api/transactions.csv?'+tagq+'&limit=1&offset=9999') as response:
                    assert response.headers['Content-Type'] == 'text/csv; charset=utf-8'
                    assert 'attachment' in response.headers['Content-Disposition']
                    rows = list(csv.DictReader(io.StringIO(response.read().decode('utf-8-sig'))))
                assert [r['id'] for r in rows] == [t['id'] for t in listed['items']]
                assert len(rows) == listed['total'] == 1
                assert sum(int(r['amount_cents']) for r in rows) == listed['sum_cents'] == target['amount_cents']
                assert rows[0]['date'] == target['date']
                expected = "'"+note if note.lstrip().startswith(('=','+','-','@')) or note.startswith(('\t','\r','\n')) else note
                assert rows[0]['note'] == expected
                assert json.loads(rows[0]['tags']) == tags
                api('POST',f'/api/feedback/{note_id}/undo')
                amount = abs(target['amount_cents'])
                first = rng.randrange(1,amount)
                split = api('POST','/api/feedback',{'target':'txn','id':tid,'action':'split','parts':[{'category':cats[0],'amount_cents':first},{'category':cats[1],'amount_cents':amount-first}]})['id']
                parts = api('GET','/api/transactions?'+urllib.parse.urlencode({'tags':json.dumps(tags)}))
                assert parts['total'] == 2
                assert sum(t['amount_cents'] for t in parts['items']) == target['amount_cents']
                assert sum(t['spend'] for t in parts['items']) == 2
                assert all(t['split_of'] == tid for t in parts['items'])
                observed_count=api('GET','/api/transactions/'+parts['items'][0]['id'])['merchant_stats']['count']
                assert observed_count==merchant_count,('canonical charge count',merchant_count,observed_count)
                note_id = api('POST','/api/feedback',{'target':'txn','id':tid,'action':'note','note':'Split note'})['id']
                assert api('GET','/api/transactions/'+parts['items'][0]['id'])['note'] == 'Split note'
                api('POST',f'/api/feedback/{note_id}/undo')
                api('PATCH','/api/transactions/'+parts['items'][0]['id'],{'reviewed':False})
                assert all(not t['confirmed'] for t in api('GET','/api/transactions?'+urllib.parse.urlencode({'tags':json.dumps(tags)}))['items'])
                api('POST',f'/api/feedback/{split}/undo')
                assert api('GET',path)['amount_cents'] == target['amount_cents']
            for reviewed in [False,True,False]:
                api('POST','/api/feedback',{'target':'txn','id':tid,'action':'reviewed','reviewed':reviewed})
                assert api('GET',path)['confirmed'] is reviewed
            incoming=next(t for t in original if t['amount_cents']>10 and not t['pending'] and not t['split_of'])
            for case in range(12):
                first=rng.randrange(1,incoming['amount_cents'])
                fid=api('POST','/api/feedback',{'target':'txn','id':incoming['id'],'action':'split','parts':[{'category':incoming['category'],'amount_cents':first},{'category':incoming['category'],'amount_cents':incoming['amount_cents']-first}]})['id']
                rows=[t for t in api('GET','/api/transactions?limit=500')['items'] if t['split_of']==incoming['id']]
                assert len(rows)==2 and sum(t['amount_cents'] for t in rows)==incoming['amount_cents']
                assert all(t['role']==incoming['role'] and t['spend']==incoming['spend'] for t in rows)
                api('POST',f'/api/feedback/{fid}/undo')
                assert api('GET','/api/transactions/'+incoming['id'])['amount_cents']==incoming['amount_cents']
            long_note = 'é'*500
            note_id = api('POST','/api/feedback',{'target':'txn','id':tid,'action':'note','note':long_note})['id']
            assert api('GET',path)['note'] == long_note
            api('POST',f'/api/feedback/{note_id}/undo')
            proc.terminate(); proc.wait(timeout=10)
            proc = start()
            assert api('GET',path)['tags'] == tags
            assert api('GET',path)['confirmed'] is False
            for bad in [None,'Travel',[3],[''],['x'*61],['\n=1']]:
                try:
                    api('PATCH',path,{'tags':bad})
                except urllib.error.HTTPError as error:
                    assert error.code == 400
                else:
                    raise AssertionError(('invalid tags accepted',bad))
            assert api('GET',path)['tags'] == tags
            proc.terminate(); proc.wait(timeout=10)
            expected_spend = 0
            generated = []
            with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db, sqlite3.connect(root/'hub/hub.sqlite') as hub:
                aid, iid = db.execute('SELECT account_id,item_id FROM accounts LIMIT 1').fetchone()
                for case in range(12):
                    amount = rng.randrange(100,100000)
                    first = rng.randrange(1,amount)
                    expected_spend += amount
                    pending, posted = f'scenario-pending-{case}', f'scenario-posted-{case}'
                    generated.append((pending,posted,amount))
                    hub.execute("INSERT INTO txn_overrides(transaction_id,tags,note,updated_at) VALUES(?,?,'Pending note','2030-06-15')",(pending,json.dumps(['Pending tag'])))
                    for ident, is_pending in [(pending,1),(posted,0)]:
                        db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,merchant_name,pending,pending_transaction_id,category_primary,updated_at) VALUES(?,?,?,'2030-06-15',?,'USD','Scenario charge','Scenario charge',?,?,'FOOD_AND_DRINK','2030-06-15T12:00:00Z')",(ident,aid,iid,amount,is_pending,None if is_pending else pending))
                    rid = hub.execute("INSERT INTO receipts(created_at,updated_at,status,source,total_cents,store) VALUES('2030-06-15','2030-06-15','linked','test',?,'Scenario shop')",(amount,)).lastrowid
                    hub.execute("INSERT INTO receipt_links(receipt_id,transaction_id,state,created_at,updated_at) VALUES(?,?,'linked','2030-06-15','2030-06-15')",(rid,posted))
                    for ident in [pending,posted]:
                        for part, (category, value) in enumerate(zip(cats,[first,amount-first]),1):
                            hub.execute("INSERT INTO txn_splits(transaction_id,part,category,amount_cents,created_at,source,receipt_id) VALUES(?,?,?,?,'2030-06-15',?,?)",(ident,part,category,value,'user' if ident == pending else 'receipt',None if ident == pending else rid))
            proc = start()
            scenario = api('GET','/api/transactions?q=Scenario&limit=500')
            assert scenario['total'] == 48
            assert scenario['spend_cents'] == expected_spend
            for pending,posted,amount in generated:
                rows = [t for t in scenario['items'] if t['split_of'] in [pending,posted]]
                assert len(rows) == 4
                for ident in [pending,posted]:
                    assert sum(t['amount_cents'] for t in rows if t['split_of'] == ident) == -amount
                assert all(t['role']=='superseded' and not t['spend'] for t in rows if t['pending'])
                assert all(t['spend'] for t in rows if not t['pending'])
                stats=api('GET','/api/transactions/'+posted)['merchant_stats']
                assert stats['count']==12 and stats['total_cents']==-expected_spend,stats
                assert all(t['tags']==['Pending tag'] and t['note']=='Pending note' for t in rows)
                api('PATCH','/api/transactions/'+posted,{'tags':['Posted tag']})
                changed = api('GET','/api/transactions/'+posted)
                assert changed['tags']==['Posted tag'] and changed['note']=='Pending note'
            proc.terminate(); proc.wait(timeout=10)
            with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db, sqlite3.connect(root/'hub/hub.sqlite') as hub:
                for case in range(601):
                    db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,pending,updated_at) VALUES(?,?,?,'2030-06-14',?,'USD','Bulk export',0,'2030-06-15')",(f'bulk-{case}',aid,iid,case+1))
                db.execute("INSERT INTO transactions(transaction_id,account_id,item_id,date,amount_cents,currency,name,pending,pending_transaction_id,updated_at) VALUES('transition-posted',?,?,'2030-06-15',1001,'USD','Receipt transition',0,'gone-pending','2030-06-15')",(aid,iid))
                rid=hub.execute("INSERT INTO receipts(created_at,updated_at,status,source,total_cents,subtotal_cents,tax_cents,store,purchased_at) VALUES('2030-06-15','2030-06-15','pending_hint','test',1001,1001,0,'Synthetic shop','2030-06-15')").lastrowid
                for line,(category,amount) in enumerate(zip(cats,[333,668]),1):
                    hub.execute("INSERT INTO receipt_items(receipt_id,line,description,line_cents,category,cat_source) VALUES(?,?,?,?,?,'line')",(rid,line,'Synthetic item',amount,category))
                hub.execute("INSERT INTO receipt_links(receipt_id,transaction_id,state,created_at,updated_at) VALUES(?,'gone-pending','pending_hint','2030-06-15','2030-06-15')",(rid,))
            subprocess.run([binary,'schedule','--once','--jobs','receipts'],env=env|{'MONEYHUB_RECEIPTS':'1'},check=True,capture_output=True)
            proc=start()
            bulk=api('GET','/api/transactions?q=Bulk%20export&limit=500')
            assert bulk['total']==601 and len(bulk['items'])==500 and bulk['next_offset']==500
            with request('GET','/api/transactions.csv?q=Bulk%20export&limit=1') as response:
                rows=list(csv.DictReader(io.StringIO(response.read().decode('utf-8-sig'))))
            assert list(rows[0])[0]=='id' and len(rows)==601 and len({r['id'] for r in rows})==601
            assert sum(int(r['amount_cents']) for r in rows)==-180901
            # Words in any order, a month and whole dollars: the list, its pages, its totals and the export agree.
            words='/api/transactions?q=june%20%241%20export%20bulk'
            whole=api('GET',words+'&limit=500')
            assert whole['total']==len(whole['items'])==100 and whole['sum_cents']==-sum(range(100,200)),whole['total']
            paged,offset=[],0
            while offset is not None:
                part=api('GET',f'{words}&limit=30&offset={offset}')
                assert [part[k] for k in ('total','sum_cents','spend_cents')]==[whole[k] for k in ('total','sum_cents','spend_cents')]
                paged+=part['items']; offset=part['next_offset']
            assert [t['id'] for t in paged]==[t['id'] for t in whole['items']]
            with request('GET',words.replace('?','.csv?')) as response:
                assert [r['id'] for r in csv.DictReader(io.StringIO(response.read().decode("utf-8-sig")))]==[t['id'] for t in paged]
            assert api('GET','/api/transactions?q=inf')['total']==0
            # One folder, the same money on every screen and on the command line.
            key=bulk['items'][0]['merchant_key']
            slug=api('POST','/api/feedback',{'target':'folder','action':'create','name':'Bulk folder'})['folder']['slug']
            api('POST','/api/feedback',{'target':'folder','action':'add','slug':slug,'kind':'merchant','ref':key})
            page=api('GET',f'/api/folders/{slug}')
            card=next(f for f in api('GET','/api/folders')['folders'] if f['slug']==slug)
            bar=next(f for f in api('GET','/api/category-bars?period=month')['folders'] if f['slug']==slug)
            told=subprocess.run([binary,'spend','--folder',slug,'--period','2030-06','--json'],env=env,check=True,capture_output=True,text=True).stdout
            shown=[page['spend_cents'],card['month_spend_cents'],bar['spent_cents'],json.loads(told)['spend_cents'],api('GET',f'/api/transactions?folder={slug}')['spend_cents']]
            assert shown==[180901]*5,shown
            transition=api('GET','/api/transactions?q=Receipt%20transition')
            assert transition['spend_cents']==1001 and transition['total']==2,transition
            receipt=api('GET',f'/api/receipts/{rid}')
            assert receipt['charge']['state']=='linked' and receipt['charge']['transaction_id']=='transition-posted'
            assert sum(t['amount_cents'] for t in transition['items'])==-1001
            assert all(t['split_of']=='transition-posted' for t in transition['items'])
            print(json.dumps({'generated_cases':24,'inflow_split_cases':12,'pending_posted_pairs':12,'csv_rows':601,'folder_same_everywhere':True,'pending_receipt_retarget':True,'canonical_charge_count':True,'tags_undo_reload':True,'csv_scope_integer_cents_dates_utf8_formula_safety':True,'split_conservation_no_dropped_rows':True,'review_reload':True,'recurring_feedback_undo':True}))
        finally:
            proc.terminate(); proc.wait(timeout=10)


if __name__ == '__main__':
    run(str(Path(sys.argv[1]).resolve()))
