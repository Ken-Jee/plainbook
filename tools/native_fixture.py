import json
import os
import sqlite3
from datetime import date
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from moneyhub_oss import fixture
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config


def migrate_native(store):
    from tools.native_checks.migrations import catalog
    with sqlite3.connect(store / 'hub/hub.sqlite') as db:
        version = db.execute('SELECT max(version) FROM schema_migrations').fetchone()[0]
        for number, name, sql in catalog(Path(__file__).resolve().parents[1]):
            if number > version:
                db.executescript(sql)
                db.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)", (number,name,'2026-10-24T00:00:00Z'))


def build(store, native=False):
    if store.exists():
        raise ValueError('choose a fresh synthetic store directory')
    store.mkdir(parents=True, mode=0o700)
    os.environ['MONEYHUB_TODAY'] = '2026-10-24'
    counts = fixture.build(store / 'money.sqlite', date(2026, 10, 24))
    hub = Hub(Config(bank_db=store / 'money.sqlite', data_dir=store / 'hub', no_auth=True))
    try:
        fixture.seed_hub(hub, counts['payday_anchor'])
    finally:
        hub.close()
    if native:
        migrate_native(store)
    return {'accounts': counts['accounts'], 'transactions': counts['transactions']}


if __name__ == '__main__':
    print(json.dumps(build(Path(sys.argv[1]).resolve(), native='--native' in sys.argv[2:])))
