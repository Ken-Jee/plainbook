import argparse
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from native_identity import Installation

BINARY = None
OBSERVATIONS = []


class Widgets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='widgets-')
        self.root = Path(self.tmp.name)
        self.app = Installation(self.root, binary=BINARY)
        self.app.start()
        self.cookie = self.app.login()

    def tearDown(self):
        self.app.stop()
        self.tmp.cleanup()

    def grant(self, **scope):
        return self.app.api('POST', '/api/agents/tokens', {
            'label': 'Synthetic widget', 'ttl_days': 1,
            'scopes': [{'data_type':'widgets', 'mode':'read', 'redaction':'full', **scope}]},
            cookie=self.cookie, status=201)

    def snapshot(self, token, status=200):
        before = hashlib.sha256((self.root/'bank.sqlite').read_bytes()).hexdigest()
        value = self.app.api('GET', '/api/agent/v1/widgets', bearer=token, status=status)
        self.assertEqual(hashlib.sha256((self.root/'bank.sqlite').read_bytes()).hexdigest(), before)
        return value

    def test_scoped_dates_exact_cents_and_row_completeness(self):
        grant = self.grant(accounts=['acc_chk_synthetic'], date_from='2030-06-10', date_to='2030-06-15')
        value = self.snapshot(grant['token'])
        with sqlite3.connect(self.root/'bank.sqlite') as bank:
            expected = bank.execute('SELECT transaction_id,date,-amount_cents FROM transactions WHERE account_id=? AND date BETWEEN ? AND ? ORDER BY date DESC,transaction_id',
                                    ('acc_chk_synthetic', '2030-06-10', '2030-06-15')).fetchall()
        self.assertGreater(len(expected), 0)
        rows = value['recent']['items']
        self.assertEqual([(r['id'], r['date'], r['amount_cents']) for r in rows], expected[:6])
        self.assertEqual(value['recent']['total'], len(expected))
        self.assertEqual(value['recent']['truncated'], len(expected) > 6)
        self.assertEqual(len({r['id'] for r in rows}), len(rows))
        self.assertEqual(value['upcoming']['status'], 'unavailable')
        self.assertEqual(value['safe_to_spend']['amount_cents'], None)
        self.assertEqual(value['safe_to_spend']['until'], None)
        self.assertEqual(value['upcoming']['total'], None)
        self.assertNotIn('acc_sav_synthetic', json.dumps(value))
        OBSERVATIONS.append({'case': 'scoped dates/cents/unique bounded rows', 'matched': len(rows), 'total': len(expected)})

    def test_forbidden_data_cannot_change_payload_or_revision(self):
        grant = self.grant(accounts=['acc_chk_synthetic'], date_from='2030-06-10', date_to='2030-06-15')
        before = self.snapshot(grant['token'])
        with sqlite3.connect(self.root/'bank.sqlite') as bank:
            bank.execute("UPDATE balances SET current_cents=987654321 WHERE account_id='acc_sav_synthetic'")
            bank.execute("UPDATE transactions SET amount_cents=987654321,name='FORBIDDEN WIDGET MARKER' WHERE account_id!='acc_chk_synthetic' OR date<'2030-06-10' OR date>'2030-06-15'")
        after = self.snapshot(grant['token'])
        before.pop('calculated_at'); after.pop('calculated_at')
        self.assertEqual(before, after)
        self.assertNotIn('FORBIDDEN WIDGET MARKER', json.dumps(after))
        OBSERVATIONS.append({'case': 'forbidden account/date noninterference including revision', 'unchanged': True})

    def test_full_projection_reuses_canonical_rust_and_is_bounded(self):
        value = self.snapshot(self.grant()['token'])
        home = self.app.api('GET', '/api/home', cookie=self.cookie)
        source = home['safe']
        if source['complete']:
            self.assertEqual(value['safe_to_spend']['amount_cents'], source['safe_cents'])
        else:
            self.assertIsNone(value['safe_to_spend']['amount_cents'])
        self.assertEqual(value['safe_to_spend']['until'], source['until'])
        self.assertEqual(value['upcoming']['status'], 'available')
        rows = value['upcoming']['items']
        self.assertLessEqual(len(rows), 6)
        self.assertEqual([r['date'] for r in rows], sorted(r['date'] for r in rows))
        self.assertEqual(len({r['id'] for r in rows}), len(rows))
        self.assertEqual(value['upcoming']['truncated'], value['upcoming']['total'] > 6)
        code, headers, _ = self.app.request('GET', '/api/agent/v1/widgets', bearer=self.grant()['token'])
        self.assertEqual(code, 200)
        self.assertEqual(headers['cache-control'], 'no-store')
        OBSERVATIONS.append({'case': 'full canonical safe projection/bounded upcoming/no-store', 'safe_complete': source['complete']})

    def test_upcoming_keeps_a_late_bill_and_drops_pay_that_is_switched_off(self):
        self.app.sql("INSERT INTO bills(label, due_day, amount_cents, variable, source, created_at, updated_at, kind, cadence, next_date, state, active) "
                     "VALUES('Late rent', 12, 90000, 0, 'manual', 'x', 'x', 'bill', 'monthly', '2030-06-12', 'confirmed', 1)")
        self.app.sql("INSERT INTO pay_series(source, label, cadence, anchor_date, amount_cents, active, created_at, updated_at) "
                     "VALUES('hand', 'Old job', 'weekly', '2030-06-16', 50000, 0, 'x', 'x')")
        rows = self.snapshot(self.grant()['token'])['upcoming']['items']
        self.assertEqual([(r['label'], r['date'], r['amount_cents']) for r in rows][0], ('Late rent', '2030-06-12', 90000))
        self.assertNotIn('Old job', [r['label'] for r in rows])
        OBSERVATIONS.append({'case': 'late bill kept, switched-off pay dropped', 'matched': len(rows)})

    def test_revoked_expired_foreign_and_restarted_authority(self):
        grant = self.grant()
        self.snapshot(grant['token'])
        self.app.api('POST', '/api/agents/tokens/'+str(grant['id'])+'/revoke', {}, cookie=self.cookie)
        self.snapshot(grant['token'], 401)
        expired = self.grant()
        self.app.sql("UPDATE agent_tokens SET expires_at='2000-01-01T00:00:00Z' WHERE id=?", (expired['id'],))
        self.snapshot(expired['token'], 401)
        with tempfile.TemporaryDirectory(prefix='widget-foreign-') as tmp:
            other = Installation(Path(tmp), binary=BINARY)
            try:
                other.start()
                other.api('GET', '/api/agent/v1/widgets', bearer=grant['token'], status=401)
            finally:
                other.stop()
        self.app.stop(); self.app.start()
        self.snapshot(grant['token'], 401)
        OBSERVATIONS.append({'case': 'revoked/expired/foreign/restart', 'denied': True})

    def test_csv_without_a_balance_keeps_linked_checking_forecasts(self):
        token = self.grant()['token']
        code, _, _ = self.app.request('POST', '/api/files/upload?name=shop.csv&account=Daily',
                                      b'Date,Description,Amount\n2030-01-01,Store,-1\n',
                                      cookie=self.cookie, headers={'Content-Type': 'application/octet-stream'})
        self.assertEqual(code, 201)
        subprocess.run([self.app.binary, 'schedule', '--once', '--jobs', 'uploads'],
                       env=self.app.env, check=True, capture_output=True, timeout=120)
        with sqlite3.connect(self.root/'bank.sqlite') as bank:
            self.assertEqual(bank.execute("SELECT count(*) FROM accounts LEFT JOIN balances USING(account_id) "
                                          "WHERE name='Daily' AND fetched_at IS NULL").fetchone(), (1,))
        snapshot = self.snapshot(token)
        self.assertEqual(snapshot['upcoming']['status'], 'available')
        self.assertEqual(snapshot['safe_to_spend']['status'], 'available')
        self.assertEqual(snapshot['safe_to_spend']['amount_cents'],
                         self.app.api('GET', '/api/home', cookie=self.cookie)['safe']['safe_cents'])

    def test_a_legacy_mislabeled_balance_cannot_enable_dollar_forecasts(self):
        token = self.grant()['token']
        with sqlite3.connect(self.root/'bank.sqlite') as bank:
            bank.execute("UPDATE transactions SET currency='EUR' WHERE account_id='acc_chk_synthetic'")
        snapshot = self.snapshot(token)
        self.assertEqual(snapshot['safe_to_spend']['reason'], 'unsupported_household_currency')
        self.assertEqual(snapshot['upcoming']['reason'], 'unsupported_household_currency')
        accounts = self.app.api('GET', '/api/accounts', cookie=self.cookie)
        account = next(a for a in accounts['accounts'] if a['account_id'] == 'acc_chk_synthetic')
        self.assertTrue(account['currency_excluded'])
        self.assertIsNone(account['current_cents'])
        self.assertIn('acc_chk_synthetic', accounts['net_worth']['excluded_account_ids'])

    def test_missing_empty_or_mixed_currency_withholds_household_amount(self):
        token = self.grant()['token']
        for currency in (None, '', 'EUR'):
            with self.subTest(currency=currency):
                with sqlite3.connect(self.root/'bank.sqlite') as bank:
                    bank.execute("UPDATE balances SET currency=? WHERE account_id='acc_chk_synthetic'", (currency,))
                value = self.snapshot(token)['safe_to_spend']
                self.assertEqual(value['status'], 'unavailable')
                self.assertIsNone(value['amount_cents'])
                self.assertIsNone(value['currency'])
        for currency in ('EUR', 'ZZZ'):
            with self.subTest(all_accounts_currency=currency):
                with sqlite3.connect(self.root/'bank.sqlite') as bank:
                    bank.execute('UPDATE balances SET currency=?', (currency,))
                value = self.snapshot(token)
                self.assertEqual(value['safe_to_spend']['reason'], 'unsupported_household_currency')
                self.assertIsNone(value['safe_to_spend']['amount_cents'])
                self.assertIsNone(value['safe_to_spend']['currency'])
                self.assertEqual(value['upcoming']['reason'], 'unsupported_household_currency')
                self.assertEqual(value['upcoming']['items'], [])
                self.assertIsNone(value['upcoming']['total'])
        OBSERVATIONS.append({'case': 'missing/empty/mixed/non-USD currency cannot label household forecasts', 'withheld': True})

    def test_masked_scope_metadata_does_not_echo_raw_account_ids(self):
        grant = self.app.api('POST', '/api/agents/tokens', {
            'label':'Synthetic masked widget',
            'scopes':[{'data_type':'widgets','mode':'read','accounts':['acc_chk_synthetic']}]},
            cookie=self.cookie, status=201)
        value = self.snapshot(grant['token'])
        self.assertEqual(value['scope'][0]['redaction'], 'masked')
        self.assertEqual(value['scope'][0]['accounts'], ['****etic-2'])  # three synthetic ids end in 'etic'; checking sorts second
        self.assertNotIn('acc_chk_synthetic', json.dumps(value))
        self.assertEqual(value['safe_to_spend']['status'], 'unavailable')
        OBSERVATIONS.append({'case': 'masked scope metadata excludes raw selected account identifiers', 'masked': True})

    def test_all_account_date_and_redaction_limits_still_withhold_aggregates(self):
        for redaction in ('full', 'masked'):
            with self.subTest(redaction=redaction):
                token = self.grant(redaction=redaction, date_from='2030-06-10', date_to='2030-06-15')['token']
                before = self.snapshot(token)
                with sqlite3.connect(self.root/'bank.sqlite') as bank:
                    expected = bank.execute("SELECT transaction_id,date,-amount_cents FROM transactions WHERE date BETWEEN '2030-06-10' AND '2030-06-15' ORDER BY date DESC,transaction_id").fetchall()
                    bank.execute("UPDATE transactions SET amount_cents=98765431,name='OUTSIDE DATE MARKER' WHERE date<'2030-06-10' OR date>'2030-06-15'")
                after = self.snapshot(token)
                before.pop('calculated_at'); after.pop('calculated_at')
                self.assertEqual(before, after)
                self.assertEqual([(r['id'],r['date'],r['amount_cents']) for r in after['recent']['items']], expected[:6])
                self.assertEqual(after['recent']['total'], len(expected))
                self.assertEqual(after['safe_to_spend']['reason'], 'requires_full_household_scope')
                self.assertIsNone(after['upcoming']['total'])
        masked_all = self.snapshot(self.grant(redaction='masked')['token'])
        self.assertEqual(masked_all['safe_to_spend']['reason'], 'requires_full_household_scope')
        self.assertEqual(masked_all['upcoming']['items'], [])
        OBSERVATIONS.append({'case': 'all-account date/redaction matrix and revision noninterference', 'unchanged': True})

    def test_display_labels_are_utf8_bounded_without_changing_money_or_members(self):
        token = self.grant(accounts=['acc_chk_synthetic'])['token']
        before = self.snapshot(token)
        transaction = before['recent']['items'][0]['id']
        long_label = '🧪' * 240 + ' untrusted label'
        with sqlite3.connect(self.root/'bank.sqlite') as bank:
            bank.execute('UPDATE transactions SET name=?,merchant_name=? WHERE transaction_id=?', (long_label, long_label, transaction))
        after = self.snapshot(token)
        self.assertEqual([(r['id'],r['date'],r['amount_cents'],r['currency']) for r in before['recent']['items']],
                         [(r['id'],r['date'],r['amount_cents'],r['currency']) for r in after['recent']['items']])
        self.assertEqual(after['recent']['total'], before['recent']['total'])
        row = next(r for r in after['recent']['items'] if r['id'] == transaction)
        self.assertEqual(row['label'], long_label[:120])
        with sqlite3.connect(self.root/'bank.sqlite') as bank:
            bank.execute('DELETE FROM transactions')
        full = self.grant()['token']
        bill = self.app.api('POST','/api/bills',{'label':'Synthetic label boundary','amount_cents':12345,
                            'kind':'bill','cadence':'weekly','next_date':'2030-06-16'},cookie=self.cookie,status=201)
        full_before = self.snapshot(full)
        forecast_label = '🌿' * 240 + ' forecast label'
        self.app.sql('UPDATE bills SET label=? WHERE id=?', (forecast_label, bill['id']))
        plan = self.app.api('GET', '/api/planner', cookie=self.cookie)
        canonical = [r for column in [plan['current'], *plan['columns']] for r in column['bills']
                     if r['key'] == 'bill:'+str(bill['id'])]
        self.assertTrue(any(r['date']=='2030-06-16' and r['amount_cents']==12345 and r['label']==forecast_label for r in canonical))
        full_after = self.snapshot(full)
        self.assertEqual(full_after['safe_to_spend'], full_before['safe_to_spend'])
        self.assertEqual(full_after['upcoming']['total'], full_before['upcoming']['total'])
        self.assertEqual(sorted((r['id'],r['date'],r['amount_cents']) for r in full_after['upcoming']['items']),
                         sorted((r['id'],r['date'],r['amount_cents']) for r in full_before['upcoming']['items']))
        self.assertTrue(any(r['label']==forecast_label[:120] and r['amount_cents']==12345 and r['date']=='2030-06-16' for r in full_after['upcoming']['items']))
        OBSERVATIONS.append({'case': 'UTF-8 display-label bounds preserve exact IDs/dates/cents/member counts', 'preserved': True})

    def test_only_dedicated_readonly_grant_and_no_arguments(self):
        token = self.grant()['token']
        for path in ['/api/agent/v1/widgets?account=acc_sav_synthetic', '/api/agent/v1/widgets?limit=500', '/api/agent/v1/widgets?from=not-a-date']:
            self.app.api('GET', path, bearer=token, status=400)
        self.app.api('POST', '/api/agent/v1/widgets', {}, bearer=token, status=405)
        self.app.api('GET', '/api/agent/v1/widgets', cookie=self.cookie, status=401)
        self.app.api('GET', '/api/agent/v1/widgets', status=401)
        regular = self.app.grant(self.cookie)
        self.snapshot(regular, 403)
        self.app.api('POST', '/api/agents/tokens', {'label':'Synthetic invalid', 'scopes':[{'data_type':'widgets','mode':'write'}]}, cookie=self.cookie, status=400)
        OBSERVATIONS.append({'case': 'credential/method/argument validation', 'denied': True})

    def test_widget_credential_cannot_mutate_by_http_mcp_stdio_or_owner_routes(self):
        token = self.grant()['token']
        args = {'transaction_id':'synthetic-denied','note':'must never persist'}
        before = self.app.api('GET', '/api/feedback', cookie=self.cookie)
        self.app.api('POST', '/api/agent/v1/call/add_note', args, bearer=token, status=403)
        message = {'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':'add_note','arguments':args}}
        reply = self.app.api('POST', '/mcp', message, bearer=token)
        self.assertIn('error', json.dumps(reply).lower())
        run = subprocess.run([BINARY, 'mcp', '--stdio'], input=json.dumps(message)+'\n', text=True, capture_output=True,
                             env=self.app.env | {'MONEYHUB_AGENT_TOKEN':token}, timeout=30)
        self.assertEqual(run.returncode, 0)
        self.assertIn('error', run.stdout.lower())
        self.app.api('POST', '/api/feedback', {'target':'transaction','action':'note',**args}, bearer=token, status=401)
        self.app.api('POST', '/api/agents/tokens', {'label':'Synthetic escape','scopes':[]}, bearer=token, status=401)
        self.assertEqual(self.app.api('GET', '/api/feedback', cookie=self.cookie), before)
        OBSERVATIONS.append({'case': 'HTTP/MCP/stdio/owner/admin write denials', 'unchanged': True})


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('binary')
    parser.add_argument('--out', type=Path)
    args, rest = parser.parse_known_args()
    BINARY = str(Path(args.binary).resolve())
    program = unittest.main(argv=['native_widgets', *rest], exit=False)
    if args.out:
        args.out.write_text(json.dumps({'tests':program.result.testsRun, 'failures':len(program.result.failures),
                                       'errors':len(program.result.errors), 'observations':OBSERVATIONS}, indent=2))
    raise SystemExit(not program.result.wasSuccessful())
