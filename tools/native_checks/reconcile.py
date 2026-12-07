import argparse
from datetime import date,timedelta
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile


def run(reference,binary):
    sys.path.insert(0,str(reference))
    from moneyhub_oss import fixture
    from moneyhub_oss.api import Hub
    from moneyhub_oss.config import Config
    day=date(2030,6,15)
    os.environ['MONEYHUB_TODAY']=day.isoformat()
    results=[]
    with tempfile.TemporaryDirectory(prefix='money-public-snapshots-') as temporary:
        for name,kind,gap,age,expected_ok in [('credit-newest-ahead','credit',1000,1,False),
                                            ('checking-newest-ahead','depository',1000,1,False),
                                            ('credit-matches','credit',0,1,True),
                                            ('credit-ahead-old','credit',1000,4,False)]:
            store=Path(temporary)/name
            store.mkdir()
            bank=store/'money.sqlite'
            fixture.build(bank,day)
            with sqlite3.connect(bank) as connection:
                aid=connection.execute('SELECT account_id FROM accounts WHERE type=? LIMIT 1',(kind,)).fetchone()[0]
                connection.execute('DELETE FROM transactions WHERE account_id=?',(aid,))
                connection.execute('DELETE FROM balances WHERE account_id=?',(aid,))
                for days_ago,current in [(age+1,10000),(age,10000),(0,10000+gap)]:
                    stamp=(day-timedelta(days=days_ago)).isoformat()+'T12:00:00+00:00'
                    connection.execute('INSERT INTO balances(account_id,fetched_at,current_cents,available_cents,limit_cents,currency) VALUES(?,?,?,?,?,?)',
                                       (aid,stamp,current,300000-current if kind=='credit' else current,300000 if kind=='credit' else None,'USD'))
            hub=Hub(Config(bank_db=bank,data_dir=store/'hub',no_auth=True))
            try:
                from tools.native_fixture import migrate_native
                migrate_native(store)
                request={'fn':'hub.data','args':[str(store),day.isoformat()]}
                process=subprocess.run([str(binary)],input=json.dumps(request)+'\n',capture_output=True,text=True,timeout=30)
                assert process.returncode==0,process.stderr
                response=json.loads(process.stdout)
                actual=next(c for c in response['ok']['reconcile']['checks'] if c['id']=='balances')
                assert actual['ok'] == expected_ok, (name, actual)
                results.append({'name':name,'expected_ok':expected_ok,'rust_ok':actual['ok']})
            finally:
                hub.close()
    return {'cases':len(results),'passed':len(results),'results':results}


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--reference',type=Path,required=True)
    parser.add_argument('--rust',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    args=parser.parse_args()
    result=run(args.reference.resolve(),args.rust.resolve())
    args.out.write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:result[k] for k in ('cases','passed')}))
    raise SystemExit(0)
