import argparse
import base64
import csv
from contextlib import contextmanager
from datetime import date, timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from urllib.parse import quote

from unittest import mock

import native_identity as identity

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jQ1sAAAAASUVORK5CYII=')
TRACE = []
BASELINE = None


class OwnerInstallation(identity.Installation):
    def request(self, method, path, body=None, **options):
        bank = self.root/'bank.sqlite'
        before = hashlib.sha256(bank.read_bytes()).hexdigest()
        result = super().request(method, path, body, **options)
        after = hashlib.sha256(bank.read_bytes()).hexdigest()
        TRACE.append({'method': method, 'path': path, 'status': result[0],
                      'cookie': bool(options.get('cookie')), 'bearer': bool(options.get('bearer')),
                      'auth_off': self.env.get('MONEYHUB_NO_AUTH') == '1',
                      'target': body.get('target') if isinstance(body, dict) else None,
                      'action': body.get('action') if isinstance(body, dict) else None,
                      'response_sha256': hashlib.sha256(result[2]).hexdigest(),
                      'bank_before': before, 'bank_after': after})
        assert before == after, ('bank store changed', method, path)
        return result


@contextmanager
def installation(plugin=None, no_auth=False, seed=False, connections=False):
    with tempfile.TemporaryDirectory(prefix='permissions-') as tmp:
        root = Path(tmp)
        app = OwnerInstallation(root, no_auth=no_auth)
        if connections:
            app.env.update(MONEYHUB_LINK_HELPER='1', MONEYHUB_BANK_SOURCE='demo')
        if seed:
            from moneyhub_oss import fixture
            from moneyhub_oss.api import Hub
            from moneyhub_oss.config import Config
            with mock.patch.dict(os.environ, {'MONEYHUB_TODAY': '2030-06-15'}):
                hub = Hub(Config(bank_db=root/'bank.sqlite', data_dir=root/'data', pin=None, no_auth=True,
                                 bind='127.0.0.1', port=0, receipts=True))
                try:
                    fixture.seed_hub(hub, (date(2030, 6, 15)-timedelta(days=1)).isoformat())
                    photo = Path(__file__).parent/'data/receipt-synthetic.jpg'
                    app.receipt_ids = fixture.seed_receipts(hub, root/'bank.sqlite', date(2030, 6, 15), photo=photo.read_bytes())
                finally:
                    hub.close()
        if plugin:
            (root/'synthetic_permissions.py').write_text(plugin.replace('MARKER', repr(str(root/'effect'))))
            app.env.update(MONEYHUB_PLUGINS='synthetic_permissions', PYTHONPATH=str(root)+':'+str(Path(__file__).resolve().parents[1]))
        try:
            app.start()
            yield app, app.login(), root
        finally:
            app.stop()


def projected_bill(app, cookie):
    bill = app.api('POST', '/api/bills', {'label': 'Synthetic projection', 'amount_cents': 1500,
                   'kind': 'bill', 'cadence': 'weekly', 'next_date': '2030-06-18'}, cookie=cookie, status=201)
    plan = app.api('GET', '/api/planner', cookie=cookie)
    return next(row for column in [plan['current'], *plan['columns']] for row in column['bills']
                if row['key'] == f'bill:{bill["id"]}')


class Permissions(unittest.TestCase):
    def test_present_unclassified_plugin_never_runs(self):
        with tempfile.TemporaryDirectory(prefix='permissions-') as tmp:
            root = Path(tmp)
            marker = root/'effect'
            (root/'synthetic_permissions.py').write_text(
                'from pathlib import Path\n'
                f'def handler(view,query):\n Path({str(marker)!r}).write_text("ran")\n return {{"rows":len(view.data()["txns"])}}\n'
                'def register(registry):\n registry.add_route("unclassified",handler)\n')
            app = OwnerInstallation(root)
            app.env.update(MONEYHUB_PLUGINS='synthetic_permissions', PYTHONPATH=str(root)+':'+str(Path(__file__).resolve().parents[1]))
            try:
                app.start()
                cookie = app.login()
                description = app.api('GET', '/api/plugins', cookie=cookie)
                self.assertIn('unclassified', description['routes'])
                code, _, _ = app.request('GET', '/api/plugins/unclassified', cookie=cookie)
                self.assertEqual(code, 403)
                self.assertFalse(marker.exists(), 'unclassified handler performed an effect')
            finally:
                app.stop()

    def test_declared_plugin_contract_and_unknown_capabilities(self):
        plugin = '''from pathlib import Path
def handler(view,query):
 p=Path(MARKER)
 p.write_text(p.read_text()+"x" if p.exists() else "x")
 return {"accounts":len(view.data()["accounts"])}
def register(registry):
 registry.add_route("reviewed",handler,permission="owner.financial.read")
 registry.add_route("unknown-capability",handler,permission="owner.all")
 registry.add_route("undeclared",handler)
'''
        for no_auth in (False, True):
            with self.subTest(no_auth=no_auth), installation(plugin, no_auth) as (app, cookie, root):
                description = app.api('GET', '/api/plugins', cookie=cookie)
                self.assertEqual(description['routes'], ['reviewed', 'undeclared', 'unknown-capability'])
                for path in ['/api/plugins/unknown-capability', '/api/plugins/undeclared',
                             '/api/plugins/%75nknown-capability?permission=owner.financial.read&actor_id=forged']:
                    self.assertEqual(app.request('GET', path, cookie=cookie)[0], 403, path)
                self.assertFalse((root/'effect').exists())
                self.assertEqual(app.api('GET', '/api/plugins/reviewed', cookie=cookie), {'accounts': 3})
                self.assertEqual(app.api('GET', '/api/plugins/%72eviewed', cookie=cookie), {'accounts': 3})
                for method, path in [('POST', '/api/plugins/reviewed'), ('HEAD', '/api/plugins/reviewed'),
                                     ('GET', '/api/plugins/reviewed/'), ('GET', '/api/plugins//reviewed'),
                                     ('GET', '/api/plugins/%2572eviewed'), ('GET', '/api/plugins/missing')]:
                    self.assertEqual(app.request(method, path, cookie=cookie)[0], 404, (method, path))
                self.assertEqual((root/'effect').read_text(), 'xx')

    def test_real_owner_read_families_and_normalized_methods(self):
        with installation() as (app, cookie, root):
            default_view = next(row['id'] for row in app.api('GET', '/api/views', cookie=cookie)['views'] if row['id'] == 'home')
            bank = hashlib.sha256((root/'bank.sqlite').read_bytes()).digest()
            families = ['meta', 'logos', 'connections', 'home', 'transactions', 'transaction-tags', 'spend',
                        'category-bars', 'periods', 'folders', 'category-hints', 'taxonomy', 'rules', 'plan',
                        'subscriptions', 'trials', 'entries', 'recurring', 'planner', 'checks', 'feedback',
                        'sync', 'reconcile', 'accounts', 'goals', 'push', 'insights',
                        'views', 'views/'+default_view, 'views/'+default_view+'/data', 'views/'+default_view+'/revisions', 'receipts',
                        'receipts/tokens', 'agents/tokens', 'agents/audit', 'passkeys', 'me', 'plugins']
            for family in families:
                with self.subTest(family=family):
                    self.assertEqual(app.request('GET', '/api/'+family, cookie=cookie)[0], 200)
            transactions = app.api('GET', '/api/transactions?limit=1', cookie=cookie)
            month = app.api('GET', '/api/transactions?month=2030-06&limit=500', cookie=cookie)
            code, headers, raw = app.request('GET', '/api/transactions.csv?month=2030-06', cookie=cookie)
            self.assertEqual(code, 200)
            self.assertTrue(headers['content-type'].startswith('text/csv'))
            exported = list(csv.DictReader(io.StringIO(raw.decode('utf-8-sig'))))
            self.assertEqual(len(exported), month['total'])
            self.assertEqual({row['id'] for row in exported}, {row['id'] for row in month['items']})
            self.assertEqual(sum(int(row['amount_cents']) for row in exported), sum(row['amount_cents'] for row in month['items']))
            occurrence = projected_bill(app, cookie)
            bounds = app.api('GET', '/api/series-rules/day-bounds?series_key='+quote(occurrence['key'], safe='')+
                             '&from_date='+occurrence['orig_date'], cookie=cookie)
            self.assertEqual((bounds['series_key'], bounds['from_date']), (occurrence['key'], occurrence['orig_date']))
            txn = transactions['items'][0]
            accounts = app.api('GET', '/api/accounts', cookie=cookie)
            self.assertEqual(len(accounts['accounts']), 3)
            expected = sum((row['current_cents'] or 0) * (-1 if row['type'] in ('credit', 'loan') else 1)
                           for row in accounts['accounts'])
            self.assertEqual(accounts['net_worth']['total_cents'], expected)
            paths = ['/api/transactions/'+quote(txn['id'], safe=''),
                     '/api/merchant/'+quote(txn['merchant_key'], safe=''), '/api/category/fun',
                     '/api/accounts/'+quote(accounts['accounts'][0]['account_id'], safe='')]
            for path in paths:
                self.assertEqual(app.request('GET', path, cookie=cookie)[0], 200, path)
            self.assertEqual(app.request('GET', '/%61pi/home', cookie=cookie)[0], 200)
            for path in ['/api/home/', '/api//home', '/api/%2568ome', '/api/hom%C4%93']:
                self.assertEqual(app.request('GET', path, cookie=cookie)[0], 404, path)
            for method in ['HEAD', 'POST', 'get', 'post', 'OPTIONS']:
                code, _, body = app.request(method, '/api/home', cookie=cookie)
                self.assertEqual(code, 404, method)
                if method == 'HEAD': self.assertEqual(body, b'')
            code, _, body = app.request('HEAD', '/api/views/'+default_view+'/data', cookie=cookie)
            self.assertEqual((code, body), (200, b''))
            self.assertEqual(app.request('GET', '/api/home')[0], 401)
            self.assertEqual(hashlib.sha256((root/'bank.sqlite').read_bytes()).digest(), bank)

    def test_upload_and_cached_logo_use_distinct_authority(self):
        with installation() as (app, cookie, root):
            logo = root/'data/logos/0123456789abcdef.png'
            logo.parent.mkdir()
            logo.write_bytes(PNG)
            self.assertEqual(app.request('GET', '/logos/'+logo.name)[0], 401)
            self.assertEqual(app.request('GET', '/logos/'+logo.name, cookie=cookie)[2], PNG)
            self.assertEqual(app.request('HEAD', '/logos/'+logo.name, cookie=cookie)[2], b'')
            token = app.api('POST', '/api/receipts/tokens', {'label': 'Synthetic upload'}, cookie=cookie, status=201)
            headers = {'Content-Type': 'image/png'}
            first = app.api('POST', '/api/receipts/upload', PNG, cookie=cookie, headers=headers, status=201)
            second = app.api('POST', '/api/receipts/upload', PNG, bearer=token['token'], headers=headers, status=201)
            self.assertNotEqual(first['id'], second['id'])
            self.assertEqual(app.sql('SELECT id,source FROM receipts ORDER BY id'),
                             [(first['id'], 'camera'), (second['id'], 'token')])
            self.assertEqual(app.sql('SELECT receipt_id,raw_sha256 FROM receipt_files ORDER BY receipt_id'),
                             [(first['id'], hashlib.sha256(PNG).hexdigest()), (second['id'], hashlib.sha256(PNG).hexdigest())])
            self.assertEqual(app.request('GET', '/api/receipts', bearer=token['token'])[0], 401)
            self.assertEqual(app.request('GET', '/logos/'+logo.name, bearer=token['token'])[0], 401)
            self.assertEqual(app.request('HEAD', '/api/receipts/upload', bearer=token['token'])[0], 405)
            app.api('POST', f'/api/receipts/tokens/{token["id"]}/revoke', {}, cookie=cookie)
            self.assertEqual(app.request('POST', '/api/receipts/upload', PNG, bearer=token['token'], headers=headers)[0], 401)
            for rid in [first['id'], second['id']]:
                app.api('POST', f'/api/receipts/{rid}/delete', {}, cookie=cookie)
                self.assertEqual(app.api('GET', f'/api/receipts/{rid}', cookie=cookie)['status'], 'deleted')

    def test_every_registered_tool_over_http_mcp_and_each_stdio_line(self):
        with installation() as (app, cookie, root):
            default_view = next(row['id'] for row in app.api('GET', '/api/views', cookie=cookie)['views'] if row['id'] == 'home')
            owner = app.api('GET', '/api/me', cookie=cookie)
            bank = hashlib.sha256((root/'bank.sqlite').read_bytes()).digest()
            txn = app.api('GET', '/api/transactions?limit=1', cookie=cookie)['items'][0]['id']
            scopes = [{'data_type': kind, 'mode': mode, 'redaction': 'full'}
                      for kind in ['accounts', 'balances', 'transactions', 'bills', 'views']
                      for mode in ['read', 'write']]
            grant = app.api('POST', '/api/agents/tokens', {'label': 'Synthetic all tools', 'scopes': scopes}, cookie=cookie, status=201)
            arguments = {
                'list_accounts': {}, 'get_balances': {}, 'search_transactions': {'limit': 2},
                'list_bills': {}, 'list_subscriptions': {}, 'spending_summary': {'period': 'this_month'},
                'safe_to_spend': {}, 'paycheck_plan': {},
                'categorize_transaction': {'transaction_id': txn, 'category': 'fun', 'scope': 'this'},
                'add_note': {'transaction_id': txn, 'note': 'Synthetic note'},
                'add_rule': {'pattern': 'synthetic permission rule', 'category': 'fun'},
                'get_view': {'id': 'home'},
                'set_view': {'id': 'permission-view', 'layout': {'version': 1, 'pages': [{'id': 'home', 'title': 'Synthetic', 'cards': []}]}},
                'render_view_data': {'id': 'home'},
            }
            listed = app.api('GET', '/api/agent/v1/tools', bearer=grant['token'])
            self.assertEqual({tool['name'] for tool in listed['tools']}, set(arguments))
            def message(index, name, args):
                return {'jsonrpc': '2.0', 'id': index, 'method': 'tools/call', 'params': {'name': name, 'arguments': args}}
            for seam in ['http', 'mcp', 'stdio']:
                calls = []
                for index, (name, original) in enumerate(arguments.items()):
                    args = dict(original)
                    if name == 'add_rule': args['pattern'] += ' '+seam
                    calls.append((name, args, message(index, name, args)))
                if seam == 'stdio':
                    completed = subprocess.run([app.binary, 'mcp', '--stdio'],
                        input=''.join(json.dumps(item[2])+'\n' for item in calls), text=True,
                        env=app.env | {'MONEYHUB_AGENT_TOKEN': grant['token']}, capture_output=True, timeout=30)
                    self.assertEqual(completed.returncode, 0, completed.stderr)
                    replies = [json.loads(line) for line in completed.stdout.splitlines()]
                    self.assertEqual(len(replies), len(arguments))
                else:
                    replies = [app.api('POST', '/api/agent/v1/call/'+name if seam == 'http' else '/mcp',
                                       args if seam == 'http' else msg, bearer=grant['token']) for name, args, msg in calls]
                for (name, _, _), reply in zip(calls, replies, strict=True):
                    with self.subTest(seam=seam, tool=name):
                        if seam != 'http':
                            self.assertFalse(reply['result']['isError'], reply)
                            reply = json.loads(reply['result']['content'][0]['text'])
                        self.assertEqual(reply['tool'], name)
                        self.assertGreater(reply['audit_id'], 0)
            rows = app.sql('SELECT actor_id,household_id,authority FROM agent_audit')
            self.assertEqual(len(rows), 3 * len(arguments))
            self.assertEqual(set(rows), {(owner['actor_id'], owner['household_id'], 'agent')})
            self.assertEqual(app.api('GET', '/api/views/permission-view', cookie=cookie)['updated_by'], f'token:{grant["id"]}')
            expected = [(owner['actor_id'], owner['household_id'])]
            self.assertEqual(app.sql("SELECT updated_actor_id,household_id FROM views WHERE id='permission-view'"), expected)
            self.assertEqual(set(app.sql("SELECT actor_id,household_id FROM view_revisions WHERE view_id='permission-view'")), set(expected))
            app.api('POST', '/api/views/permission-view/undo', {}, cookie=cookie)
            app.api('POST', '/api/views/'+default_view+'/reset', {}, cookie=cookie)
            self.assertEqual(app.api('GET', '/api/views/'+default_view, cookie=cookie)['updated_by'], 'owner')
            self.assertEqual(app.sql("SELECT updated_actor_id,household_id FROM views WHERE id='home'"), expected)
            self.assertEqual(hashlib.sha256((root/'bank.sqlite').read_bytes()).digest(), bank)
            app.api('POST', f'/api/agents/tokens/{grant["id"]}/revoke', {}, cookie=cookie)
            self.assertEqual(app.request('GET', '/api/agent/v1/tools', bearer=grant['token'])[0], 401)

    def test_feedback_attribution_and_unknown_present_undo_operation(self):
        with installation() as (app, cookie, root):
            owner = app.api('GET', '/api/me', cookie=cookie)
            txn = app.api('GET', '/api/transactions?limit=1', cookie=cookie)['items'][0]['id']
            body = {'target': 'txn', 'id': txn, 'action': 'note', 'note': 'Synthetic owner note'}
            self.assertEqual(app.request('POST', '/api/feedback', body | {'actor_id': 'forged'}, cookie=cookie)[0], 400)
            result = app.api('POST', '/api/feedback', body, cookie=cookie, status=201)
            fid = result['id']
            self.assertEqual(app.sql('SELECT actor_id,household_id,authority FROM feedback WHERE id=?', (fid,)),
                             [(owner['actor_id'], owner['household_id'], 'browser')])
            before = app.sql('SELECT * FROM txn_overrides')
            app.sql('UPDATE feedback SET target=? WHERE id=?', ('future-operation', fid))
            self.assertEqual(app.request('POST', f'/api/feedback/{fid}/undo', {}, cookie=cookie)[0], 403)
            self.assertEqual(app.sql('SELECT * FROM txn_overrides'), before)
            self.assertEqual(app.sql('SELECT undone_at FROM feedback WHERE id=?', (fid,)), [(None,)])
            app.sql('UPDATE feedback SET target=? WHERE id=?', ('txn', fid))
            app.api('POST', f'/api/feedback/{fid}/undo', {'actor_id': 'forged'}, cookie=cookie)
            self.assertEqual(app.sql('SELECT undone_by FROM feedback WHERE id=?', (fid,)), [(owner['actor_id'],)])

    def test_owner_permission_does_not_broaden_an_agent_grant(self):
        with installation() as (app, cookie, root):
            txn = app.api('GET', '/api/transactions?limit=1', cookie=cookie)['items'][0]
            scopes = [{'data_type': 'transactions', 'mode': mode, 'accounts': ['acc_chk_synthetic'],
                       'date_from': '2031-01-01', 'date_to': '2031-12-31', 'redaction': 'full'} for mode in ['read', 'write']]
            token = app.api('POST', '/api/agents/tokens', {'label': 'Synthetic restricted', 'scopes': scopes}, cookie=cookie, status=201)['token']
            before = app.sql('SELECT count(*) FROM feedback')
            args = {'transaction_id': txn['id'], 'note': 'Must not be written'}
            self.assertEqual(app.request('POST', '/api/agent/v1/call/add_note', args, bearer=token)[0], 403)
            msg = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'add_note', 'arguments': args}}
            reply = app.api('POST', '/mcp', msg, bearer=token)
            self.assertTrue(reply['result']['isError'])
            completed = subprocess.run([app.binary, 'mcp', '--stdio'], input=json.dumps(msg)+'\n', text=True,
                env=app.env | {'MONEYHUB_AGENT_TOKEN': token}, capture_output=True, timeout=30)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(json.loads(completed.stdout)['result']['isError'])
            self.assertEqual(app.sql('SELECT count(*) FROM feedback'), before)

    def test_all_feedback_targets_and_target_specific_undo(self):
        with installation(seed=True) as (app, cookie, root):
            owner = app.api('GET', '/api/me', cookie=cookie)
            transaction = app.api('GET', '/api/transactions?limit=1', cookie=cookie)['items'][0]
            recurring = app.api('GET', '/api/recurring', cookie=cookie)
            bill = app.api('POST', '/api/bills', {'label': 'Synthetic permission bill', 'due_day': 20, 'amount_cents': 1234}, cookie=cookie, status=201)
            app.sql("INSERT INTO bill_statements(biller_key,label,statement_date,amount_cents,due_date,ref_hash,imported_at) VALUES('synthetic-statement','Synthetic statement','2030-06-01',1234,'2030-06-20','synthetic-permission-ref','2030-06-15')")
            asked = app.api('GET', f'/api/receipts/{app.receipt_ids["asked"]}', cookie=cookie)
            photo = (Path(__file__).parent/'data/receipt-synthetic.jpg').read_bytes()
            self.assertEqual(app.request('GET', f'/api/receipts/{app.receipt_ids["matched"]}/photo', cookie=cookie)[2], photo)
            app.api('POST', f'/api/checks/match:{app.receipt_ids["amount"]}', {'action': 'later'}, cookie=cookie)
            cases = [
                {'target': 'txn', 'id': transaction['id'], 'action': 'note', 'note': 'Synthetic attributed note'},
                {'target': 'rule', 'action': 'create', 'pattern': 'synthetic permission target', 'category': 'fun'},
                {'target': 'merchant', 'id': transaction['merchant_key'], 'action': 'confirm'},
                {'target': 'series', 'id': recurring['series'][0]['series_key'], 'action': 'keep'},
                {'target': 'bill', 'id': str(bill['id']), 'action': 'elsewhere'},
                {'target': 'folder', 'action': 'create', 'name': 'Synthetic permission folder'},
                {'target': 'statement', 'id': 'synthetic-statement', 'action': 'not_tracked'},
                {'target': 'item', 'id': f'{app.receipt_ids["waiting"]}:1', 'action': 'category', 'scope': 'this', 'category': 'household'},
                {'target': 'receipt', 'id': asked['match']['options'][0]['id'], 'action': 'link'},
            ]
            for body in cases:
                with self.subTest(target=body['target']):
                    result = app.api('POST', '/api/feedback', body, cookie=cookie, status=201)
                    fid = result['id']
                    self.assertEqual(app.sql('SELECT actor_id,household_id,authority FROM feedback WHERE id=?', (fid,)),
                                     [(owner['actor_id'], owner['household_id'], 'browser')])
                    if body['target'] == 'folder':
                        self.assertEqual(app.request('GET', '/api/folders/'+result['folder']['slug'], cookie=cookie)[0], 200)
                    if body['target'] == 'receipt':
                        detail = app.api('GET', f'/api/receipts/{app.receipt_ids["asked"]}', cookie=cookie)
                        self.assertEqual(detail['status'], 'linked')
                        self.assertEqual(sum(abs(part['amount_cents']) for part in detail['charge']['parts']), detail['total_cents'])
                    if body['target'] == 'item':
                        detail = app.api('GET', f'/api/receipts/{app.receipt_ids["waiting"]}', cookie=cookie)
                        self.assertEqual(detail['items'][0]['category'], 'household')
                    app.api('POST', f'/api/feedback/{fid}/undo', {}, cookie=cookie)
                    self.assertEqual(app.sql('SELECT undone_by FROM feedback WHERE id=?', (fid,)), [(owner['actor_id'],)])
                    if body['target'] == 'item':
                        self.assertEqual(app.api('GET', f'/api/receipts/{app.receipt_ids["waiting"]}', cookie=cookie)['items'][0]['category'], 'shopping')
                    if body['target'] == 'receipt':
                        self.assertEqual(app.api('GET', f'/api/receipts/{app.receipt_ids["asked"]}', cookie=cookie)['status'], 'asked')

    def test_owner_mutation_dispatch_families(self):
        with installation(connections=True) as (app, cookie, root):
            def api(method, path, body=None, status=200):
                return app.api(method, path, body, status=status, cookie=cookie)
            transaction = api('GET', '/api/transactions?limit=1')['items'][0]
            recurring = api('GET', '/api/recurring')
            with self.subTest(family='transaction-taxonomy-rule-plan-goal'):
                api('PATCH', '/api/transactions/'+quote(transaction['id'], safe=''), {'note': 'Synthetic owner patch'})
                api('PATCH', '/api/merchants/'+quote(transaction['merchant_key'], safe=''), {'label': 'Synthetic merchant'})
                node = api('POST', '/api/taxonomy', {'label': 'Synthetic permission', 'parent_id': 'fun'}, 201)
                api('PATCH', '/api/taxonomy/'+node['id'], {'label': 'Synthetic permission changed'})
                rule = api('POST', '/api/rules', {'pattern': 'synthetic owner matrix', 'category': 'fun'}, 201)
                api('DELETE', '/api/rules/'+str(rule['id']), {})
                api('PUT', '/api/plan', {'category': 'fun', 'amount_cents': 12345, 'month_from': '2030-06'})
                api('POST', '/api/plan/suggest', {})
                api('DELETE', '/api/plan/fun', {})
                goal = api('POST', '/api/goals', {'name': 'Synthetic permission goal', 'target_cents': 12345}, 201)
                api('PATCH', '/api/goals/'+str(goal['id']), {'name': 'Synthetic goal changed'})
                api('DELETE', '/api/goals/'+str(goal['id']), {})
                api('PATCH', '/api/recurring/'+quote(recurring['series'][0]['series_key'], safe=''), {'status': 'keep'})
            with self.subTest(family='manual-valuations-classifications'):
                accounts = api('GET', '/api/accounts')
                initial = accounts['net_worth']['total_cents']
                row = accounts['accounts'][0]
                api('PUT', '/api/account-classifications/'+quote(row['account_id'], safe=''), {'type': row['type'], 'subtype': row['subtype']})
                asset = {'name': 'Synthetic asset', 'category': 'Property', 'balance_cents': 10000, 'balance_as_of': '2030-06-15'}
                debt = {'name': 'Synthetic debt', 'category': 'Loan', 'balance_cents': 2500, 'balance_as_of': '2030-06-15'}
                aid = api('POST', '/api/manual-assets', asset, 201)['id']
                did = api('POST', '/api/manual-debts', debt, 201)['id']
                self.assertEqual(api('GET', '/api/accounts')['net_worth']['total_cents'], initial+7500)
                api('PUT', f'/api/manual-assets/{aid}', asset | {'balance_cents': 11000})
                api('PUT', f'/api/manual-debts/{did}', debt | {'balance_cents': 3000})
                self.assertEqual(api('GET', '/api/accounts')['net_worth']['total_cents'], initial+8000)
                api('POST', '/api/valuations/snapshots', {}, 201)
                api('DELETE', f'/api/manual-assets/{aid}', {})
                api('DELETE', f'/api/manual-debts/{did}', {})
                self.assertEqual(api('GET', '/api/accounts')['net_worth']['total_cents'], initial)
            with self.subTest(family='entries-pay-series-planner-rules'):
                with installation() as (series_app, series_cookie, _):
                    def series_api(method, path, body=None, status=200):
                        return series_app.api(method, path, body, status=status, cookie=series_cookie)
                    entry = series_api('POST', '/api/entries', {'text': '$23.45 haircut cash'}, 201)
                    series_api('PATCH', '/api/entries/'+str(entry['id']), {'note': 'Synthetic updated entry'})
                    occurrence = projected_bill(series_app, series_cookie)
                    series_api('POST', '/api/planner/carry', {'on': True})
                    rule = series_api('POST', '/api/series-rules', {'series_key': occurrence['key'], 'field': 'amount', 'value': 1234, 'scope': 'one', 'from_date': occurrence['orig_date']}, 201)
                    rid = rule['rule']['id']
                    series_api('POST', f'/api/series-rules/{rid}/undo', {})
                    series_api('POST', f'/api/series-rules/{rid}/redo', {})
                    pay = series_api('POST', '/api/pay-series', {'label': 'Synthetic job', 'cadence': 'monthly', 'anchor_date': '2030-06-15', 'amount_cents': 123400}, 201)
                    series_api('PATCH', '/api/pay-series/'+str(pay['pay_series']['id']), {'amount_cents': 123500})
            with self.subTest(family='bills-subscriptions-trials-checks'):
                bill = api('POST', '/api/bills', {'label': 'Synthetic trial', 'amount_cents': 1499, 'kind': 'subscription', 'cadence': 'monthly', 'trial': True, 'trial_ends_on': '2030-06-20'}, 201)
                bid = bill['id']
                api('PATCH', f'/api/bills/{bid}', {'amount_cents': 1599})
                api('POST', '/api/subscriptions/confirm', {'items': [{'id': bid, 'ok': True}]})
                api('POST', f'/api/trials/{bid}', {'action': 'cancelled'})
                api('POST', f'/api/trials/{bid}/undo', {})
                api('POST', '/api/checks/merchant:'+quote(transaction['merchant_key'], safe=''), {'action': 'later'})
                api('POST', '/api/checks/series:'+quote(recurring['series'][0]['series_key'], safe=''), {'action': 'later'})
                api('POST', f'/api/checks/bill:{bid}', {'action': 'later'})
                api('DELETE', f'/api/bills/{bid}', {})
            with self.subTest(family='push-local-registration-and-markers'):
                public = base64.urlsafe_b64encode(b'\x04'+b'\x01'*64).decode().rstrip('=')
                auth = base64.urlsafe_b64encode(b'\x02'*16).decode().rstrip('=')
                (root/'data/vapid-public.txt').write_text(public)
                endpoint = 'https://fcm.googleapis.com/fcm/send/synthetic-permission'
                api('POST', '/api/push/subscribe', {'subscription': {'endpoint': endpoint, 'keys': {'p256dh': public, 'auth': auth}}})
                self.assertEqual(app.sql('SELECT count(*) FROM push_subscriptions'), [(1,)])
                api('PUT', '/api/push/prefs', {})
                api('POST', '/api/push/test', {}, 202)
                api('POST', '/api/push/unsubscribe', {'endpoint': endpoint})
                self.assertEqual(app.sql('SELECT count(*) FROM push_subscriptions'), [(0,)])
            with self.subTest(family='connection-intent-without-external-transport'):
                self.assertEqual(api('POST', '/api/connections/plan', {'plan': 'unknown'})['add_bank']['plan'], 'unknown')
                self.assertEqual(api('POST', '/api/connections/plan', {'plan': 'trial'}, 400)['error'][:11], 'items_used:')
                request = api('POST', '/api/connections/link', {'mode': 'add_accounts'}, 202)
                rid = request['id']
                app.sql("UPDATE link_requests SET state='ready' WHERE id=?", (rid,))
                api('POST', f'/api/connections/link/{rid}/result', {'public_token': 'public-sandbox-00000000-0000-0000-0000-000000000000', 'accounts': []})
                self.assertEqual(json.loads((root/'data/link/result.json').read_text())['id'], rid)
                api('POST', f'/api/connections/link/{rid}/exit', {})
                self.assertEqual(json.loads((root/'data/link/exit.json').read_text())['id'], rid)
            with self.subTest(family='sync-intent'):
                api('POST', '/api/sync', {}, 202)

    def test_legacy_and_attributed_audit_chain_integrity(self):
        from moneyhub_oss.agents import audit
        with tempfile.TemporaryDirectory(prefix='permissions-chain-') as tmp:
            app = OwnerInstallation(Path(tmp), binary=identity.baseline_binary(BASELINE))
            def python_verified():
                with sqlite3.connect(Path(tmp)/'data/hub.sqlite') as db:
                    db.row_factory = sqlite3.Row
                    return audit.verify_chain(db)
            try:
                app.start()
                cookie = app.login()
                token = app.grant(cookie)
                app.api('POST', '/api/agent/v1/call/list_accounts', {}, bearer=token)
                identity.prepare_upgrade(app, BASELINE)
                self.assertTrue(python_verified())
                legacy = app.sql('SELECT id,row_hash FROM agent_audit')
                self.assertEqual(len(legacy), 1)
                app.start()
                cookie = app.login()
                self.assertEqual(app.sql('SELECT id,row_hash FROM agent_audit'), legacy)
                self.assertEqual(app.sql('SELECT actor_id,household_id,authority FROM agent_audit'), [(None, None, None)])
                self.assertTrue(app.api('GET', '/api/agents/audit', cookie=cookie)['verify_chain'])
                self.assertTrue(python_verified())
                app.api('POST', '/api/agent/v1/call/list_accounts', {}, bearer=token)
                row = app.sql('SELECT id,actor_id,household_id,authority FROM agent_audit ORDER BY id DESC LIMIT 1')[0]
                rid, actor, household, authority = row
                self.assertTrue(python_verified())
                self.assertTrue(app.api('GET', '/api/agents/audit', cookie=cookie)['verify_chain'])
                for column, original in [('actor_id', actor), ('household_id', household), ('authority', authority)]:
                    for corrupt in [None, '', '0'*32 if column != 'authority' else 'local-operator', 7]:
                        with self.subTest(column=column, corrupt=corrupt):
                            app.sql(f'UPDATE agent_audit SET {column}=? WHERE id=?', (corrupt, rid))
                            self.assertFalse(python_verified())
                            self.assertFalse(app.api('GET', '/api/agents/audit', cookie=cookie)['verify_chain'])
                            app.sql(f'UPDATE agent_audit SET {column}=? WHERE id=?', (original, rid))
                app.sql('UPDATE agent_audit SET actor_id=NULL,household_id=NULL,authority=NULL WHERE id=?', (rid,))
                self.assertFalse(python_verified())
                self.assertFalse(app.api('GET', '/api/agents/audit', cookie=cookie)['verify_chain'])
                app.sql('UPDATE agent_audit SET actor_id=?,household_id=?,authority=? WHERE id=?', (actor, household, authority, rid))
                self.assertTrue(python_verified())
                self.assertTrue(app.api('GET', '/api/agents/audit', cookie=cookie)['verify_chain'])
                self.assertEqual(app.sql('SELECT row_hash FROM agent_audit WHERE id=?', (legacy[0][0],)), [(legacy[0][1],)])
            finally:
                app.stop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--baseline', type=Path, required=True)
    args, rest = parser.parse_known_args()
    identity.BINARY = str(Path(args.binary).resolve())
    BASELINE = str(args.baseline.resolve())
    program = unittest.main(argv=['native_permissions', *rest], exit=False)
    if args.out:
        args.out.write_text(json.dumps({'tests': program.result.testsRun, 'failures': len(program.result.failures),
                                       'errors': len(program.result.errors), 'requests': TRACE}, indent=2))
    raise SystemExit(not program.result.wasSuccessful())
