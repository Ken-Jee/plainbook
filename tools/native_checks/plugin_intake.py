import argparse
import base64
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
MODULE = 'from pathlib import Path\nimport os\nfrom moneyhub_oss.intake.parsers import ParseResult\nclass Parser:\n name="installed-parser"\n version="9"\n def detect(self,path):return 1.0 if path.read_text().startswith(("PLUGINBANK","PLUGINBAD")) else 0.0\n def parse(self,path):\n  if path.read_text().startswith("PLUGINBAD"):raise ValueError("synthetic plugin failure")\n  return ParseResult(rows=[{"transaction_id":"installed-txn","account_id":"installed-account","date":"2030-06-15","item_id":"installed-item","authorized_date":None,"currency":"USD","pending_transaction_id":None,"category_primary":None,"category_detailed":None,"payment_channel":None,"logo_url":None,"website":None,"amount_cents":-1250,"name":"SYNTHETIC COFFEE","merchant_name":"Synthetic Coffee","pending":0}],schema_version=1,kind="bank",account="installed-account",institution="Installed plugin bank",currency="USD",balance="12.50")\nclass Template:\n name="installed-bill"\n version="4"\n def detect(self,text):return 1.0 if "BILLPLUGIN" in text else 0.0\n def parse(self,text):\n  Path(__file__).with_name("callback-proof").write_text("bill callback ran; app settings seen: "+",".join(sorted(k for k in os.environ if k.startswith("MONEYHUB_"))))\n  return {"biller":"Synthetic Plugin Biller","amount_due_cents":1250,"due_date":"2030-06-30","period_start":None,"period_end":None}\ndef register(registry):\n registry.add_parser(Parser())\n registry.add_bill_template(Template())\n'

def run(reference, pure):
    records = []
    with tempfile.TemporaryDirectory(prefix='money-plugin-intake-') as tmp:
        root = Path(tmp)
        (root / 'mhp_installed_intake.py').write_text(MODULE)
        for case, suffix, body in [('bank', '.txt', 'PLUGINBANK synthetic bank input'), ('bill', '.txt', 'BILLPLUGIN\ncustom statement'), ('failure', '.txt', 'PLUGINBAD synthetic invalid input')]:
            path = root / ('document' + suffix)
            path.write_text(body)
            data = root / case
            data.mkdir()
            env = {k: v for k, v in os.environ.items() if not k.startswith('MONEYHUB_')}
            marker = root / 'callback-proof'
            marker.unlink(missing_ok=True)
            # The plugin host gets an allow-listed environment: the password must not reach it.
            env.update(MONEYHUB_DATA_DIR=str(data), MONEYHUB_BANK_DB=str(data / 'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_PLUGINS='mhp_installed_intake', MONEYHUB_PASSWORD='synthetic-plugin-secret', PYTHONPATH=os.pathsep.join([str(root), str(reference)]))
            setup = 'from moneyhub_oss.api import Hub;from moneyhub_oss.config import Config;hub=Hub(Config());hub.close()'
            done = subprocess.run([sys.executable, '-c', setup], env=env, capture_output=True, text=True, timeout=20)
            assert done.returncode == 0, done.stderr
            request = {'fn': 'intake', 'args': ['ingest', str(data), {'name': path.name, 'base64': base64.b64encode(path.read_bytes()).decode(), 'bank_db': str(data / 'bank.sqlite'), 'plugins': 'mhp_installed_intake'}, {}, str(data / 'hub.sqlite')]}
            done = subprocess.run([str(pure)], input=json.dumps(request) + '\n', env=env, capture_output=True, text=True, timeout=20)
            assert done.returncode == 0, done.stderr
            response = json.loads(done.stdout)
            assert 'error' not in response, response
            result = response['ok']
            assert 'value' in result, result
            result = result['value']
            with sqlite3.connect(data / 'hub.sqlite') as c:
                catalog = c.execute('SELECT parser,parser_version,status,error FROM intake_files').fetchall()
            txns = []
            if (data / 'bank.sqlite').exists():
                with sqlite3.connect(data / 'bank.sqlite') as c:
                    txns = c.execute('SELECT transaction_id,account_id,date,amount_cents,name FROM transactions').fetchall()
            if case == 'bank':
                assert result['added'] == 1 and txns[0][3] == -1250
            elif case == 'bill':
                seen = marker.read_text() if marker.exists() else ''
                assert seen.startswith('bill callback ran; app settings seen: '), seen
                assert 'MONEYHUB_PASSWORD' not in seen and 'MONEYHUB_DATA_DIR' in seen, seen
            else:
                assert catalog[0][2] == 'failed' and 'ValueError' in catalog[0][3]
            records.append(case)
    return {'cases': records, 'passed': len(records)}
if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('--reference', type=Path, required=True)
    p.add_argument('--pure', type=Path, required=True)
    p.add_argument('--out', type=Path, required=True)
    a = p.parse_args()
    result = run(a.reference.resolve(), a.pure.resolve())
    a.out.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))
