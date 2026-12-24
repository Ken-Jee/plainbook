import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import subprocess
import sys
import tempfile

def catalog(reference):
    source = reference / 'rust/crates/hub-store/src/migrations.rs'
    rows = re.findall(r'(\d+), "([^"]+)", include_str!\("([^"]+)"\)', source.read_text())
    assert rows
    return [(int(v), name, (source.parent / sql).read_text()) for v, name, sql in rows]

def snapshot(db):
    with sqlite3.connect(db) as c:
        names = [n for (n,) in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name != 'schema_migrations'")]
        return {n: ([r[1] for r in c.execute(f'PRAGMA table_info("{n}")')], c.execute(f'SELECT rowid,* FROM "{n}" ORDER BY rowid').fetchall()) for n in names}

def run(reference, binary):
    migrations = catalog(reference)
    checks = []
    with tempfile.TemporaryDirectory(prefix='native-migrations-') as tmp:
        root = Path(tmp)
        def make(name, version):
            data = root / name
            data.mkdir(mode=0o700)
            db = data / 'hub.sqlite'
            rng = random.Random(name)
            with sqlite3.connect(db) as c:
                c.execute('CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,name TEXT,applied_at TEXT)')
                for v, label, sql in migrations[:version]:
                    c.executescript(sql)
                    c.execute('INSERT INTO schema_migrations VALUES(?,?,?)', (v, label, '2030-01-01T00:00:00+00:00'))
                for table in snapshot(db):
                    cols = list(c.execute(f'PRAGMA table_info("{table}")'))
                    for _ in range(8):
                        values = {n: rng.randint(1, 100000) if 'INT' in typ.upper() else '2030-01-01' if 'date' in n else 'synthetic' for _, n, typ, _, _, pk in cols if not pk}
                        if not values:
                            continue
                        try:
                            c.execute(f'INSERT INTO "{table}"({",".join(values)}) VALUES({",".join("?" for _ in values)})', tuple(values.values()))
                        except sqlite3.IntegrityError:
                            pass
            return data, db
        def cli(data, *args, ok=True):
            env = {k:v for k,v in os.environ.items() if not k.startswith('MONEYHUB_')}
            env.update(MONEYHUB_DATA_DIR=str(data), MONEYHUB_BANK_DB=str(data/'bank.sqlite'), MONEYHUB_NO_AUTH='1', MONEYHUB_TODAY='2030-06-15', MONEYHUB_PYTHON='/absent-python')
            p = subprocess.run([str(binary), 'migrate', *args], env=env, capture_output=True, text=True, timeout=60)
            assert (p.returncode == 0) == ok, (args, p.stdout, p.stderr)
            return p.stdout
        for version in range(len(migrations)+1):
            data, db = make(f'v{version}', version)
            before = snapshot(db)
            cli(data)
            after = snapshot(db)
            for table, (cols, rows) in before.items():
                new_cols, new_rows = after[table]
                indices = [0, *(new_cols.index(col)+1 for col in cols)]
                if table == 'settings':  # an upgrade notes which program did it, and nothing else
                    noted = [row for row in new_rows if 'app.version' in row]
                    assert len(noted) == 1, (version, noted)
                    new_rows = [row for row in new_rows if row not in noted]
                assert [tuple(row[i] for i in indices) for row in new_rows] == rows, (version, table)
            with sqlite3.connect(db) as c:
                assert c.execute('SELECT version,name FROM schema_migrations ORDER BY version').fetchall() == [(v,n) for v,n,_ in migrations]
            cli(data)
            assert snapshot(db) == after
            assert db.stat().st_mode & 0o777 == 0o600
            checks.append(f'preserved-idempotent-{version}')
        for kind in ('future', 'foreign', 'gap'):
            data, db = make(kind, 3)
            with sqlite3.connect(db) as c:
                if kind == 'future': c.execute('INSERT INTO schema_migrations VALUES(?,?,?)', (len(migrations)+1,'future','synthetic'))
                elif kind == 'foreign': c.execute("UPDATE schema_migrations SET name='foreign-family' WHERE version=2")
                else: c.execute('DELETE FROM schema_migrations WHERE version=2')
            before = hashlib.sha256(db.read_bytes()).hexdigest()
            cli(data, ok=False)
            assert hashlib.sha256(db.read_bytes()).hexdigest() == before
            checks.append('refused-'+kind)
        data, db = make('rollback', 1)
        with sqlite3.connect(db) as c: c.execute('CREATE TABLE taxonomy(conflict TEXT)')
        cli(data, ok=False)
        with sqlite3.connect(db) as c: assert c.execute('SELECT version FROM schema_migrations').fetchall() == [(1,)]
        checks.append('atomic-rollback')
        data = root/'parallel'
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool: list(pool.map(lambda _: cli(data), range(6)))
        with sqlite3.connect(data/'hub.sqlite') as c: assert c.execute('SELECT max(version) FROM schema_migrations').fetchone()[0] == len(migrations)
        checks.append('six-concurrent-openers')
    return {'checks': checks}

if __name__ == '__main__':
    import argparse
    p=argparse.ArgumentParser()
    p.add_argument('--reference',type=Path,required=True)
    p.add_argument('--rust',type=Path,required=True)
    p.add_argument('--out',type=Path,required=True)
    a=p.parse_args()
    result=run(a.reference.resolve(),a.rust.resolve())
    a.out.write_text(json.dumps(result,indent=2)+'\n')
