"""Transactions more than ten years old must not break or change the money pages. Usage: native_long_history.py BINARY"""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

OLD = '2005-03-02'
OLDEST = '1965-03-02'  # before 1970, where computer clocks start counting
PAGES = ('/api/home', '/api/accounts', '/api/accounts/acc_chk_synthetic', '/api/transactions?limit=20', '/api/spend', '/api/recurring',
         '/api/subscriptions', '/api/plan', '/api/planner', '/api/insights', '/api/checks', '/api/category/dining', '/api/merchant/old%20diner',
         '/api/category-bars?period=all', '/api/category-bars?period=year', '/api/periods?kind=all', '/api/periods?kind=year', '/api/periods?kind=month')
SEARCH = '/api/transactions?q=old+diner'


def run(binary):
    with tempfile.TemporaryDirectory(prefix='long-history-') as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
        env.update(MONEYHUB_DATA_DIR=str(root/'hub'), MONEYHUB_BANK_DB=str(root/'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_TODAY='2030-06-15',
                   MONEYHUB_NOTIFIER='none', MONEYHUB_STATIC=str(Path(__file__).resolve().parents[1]/'moneyhub_oss/static'))
        subprocess.run([binary, 'fixture', env['MONEYHUB_BANK_DB'], '--as-of', '2030-06-15'], env=env, check=True, stdout=subprocess.DEVNULL)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        base = f'http://127.0.0.1:{port}'

        def get(path):
            try:
                with urllib.request.urlopen(base+path, timeout=20) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as error:
                return error.code, error.read().decode()[:200]

        def pages():
            """Start a fresh server, read every page, stop it."""
            with (root/'server.log').open('a') as log:
                proc = subprocess.Popen([binary, 'serve', '--bind', '127.0.0.1', '--port', str(port)], env=env, stdout=log, stderr=log)
            try:
                for _ in range(100):
                    try:
                        get('/api/health')
                        break
                    except OSError:
                        time.sleep(.1)
                return {p: get(p) for p in (*PAGES, SEARCH)}
            finally:
                proc.terminate()
                proc.wait(20)

        before = pages()
        broken = {p: r for p, r in before.items() if r[0] != 200 and 'old%20diner' not in p}
        assert not broken, broken
        # Past net worth moves by what was spent or received that day, on cards too.
        history = before['/api/home'][1]['net_worth_history'][:-1]
        with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
            moved = dict(db.execute("SELECT date,-sum(amount_cents) FROM transactions JOIN accounts USING(account_id) WHERE pending=0 AND type IN ('depository','credit') GROUP BY date"))
        wrong = [b['date'] for a, b in zip(history, history[1:]) if b['cents'] - a['cents'] != moved.get(b['date'], 0)]
        assert len(history) > 80 and not wrong, wrong
        with sqlite3.connect(env['MONEYHUB_BANK_DB']) as db:
            aid, iid = db.execute("SELECT account_id,item_id FROM accounts WHERE account_id='acc_chk_synthetic'").fetchone()
            db.executemany("INSERT INTO transactions(transaction_id,account_id,item_id,date,authorized_date,amount_cents,currency,name,merchant_name,pending,category_primary,category_detailed,payment_channel,updated_at) VALUES(?,?,?,?,?,?,'USD','OLD DINER','Old Diner',0,'FOOD_AND_DRINK','FOOD_AND_DRINK_RESTAURANT','in store','2030-06-15T06:31:00+00:00')",
                           [('very-old', aid, iid, OLD, OLD, 1500), ('oldest', aid, iid, OLDEST, OLDEST, 700)])
        after = pages()
        failed = {p: r for p, r in after.items() if r[0] != 200}
        assert not failed, f'transactions from {OLD} and {OLDEST} broke {failed}'
        was, now = before['/api/category/dining'][1], after['/api/category/dining'][1]
        assert now['stats']['all_time_cents'] == was['stats']['all_time_cents'] + 2200, (was['stats'], now['stats'])
        months = [m['month'] for m in now['monthly']]
        assert months[-1] == '2030-06', months[-3:]
        assert [m for m in now['monthly'] if m['month'] in {x['month'] for x in was['monthly']}] == was['monthly'], 'recent months changed'
        for page in ('/api/accounts/acc_chk_synthetic', '/api/merchant/old%20diner'):
            assert after[page][1]['monthly'][-1]['month'] == '2030-06', (page, after[page][1]['monthly'][-3:])
        bars = [r['/api/category-bars?period=all'][1]['total']['spent_cents'] for r in (before, after)]
        assert bars[1] == bars[0] + 2200, f'all-time spending {bars}'
        found = after[SEARCH][1]
        assert [t['date'] for t in found['items']] == [OLD, OLDEST], found
    print('long history: PASS')


if __name__ == '__main__':
    run(str(Path(sys.argv[1]).resolve()))
