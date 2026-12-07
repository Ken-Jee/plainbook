from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))
TODAY = "2026-10-24"
os.environ["MONEYHUB_TODAY"] = TODAY

from replay.core import Window, copy_store, first_diff  # noqa: E402
from replay.demo import build as build_demo, config_for  # noqa: E402
from replay.writes import dump, file_tree, unrandom  # noqa: E402

from moneyhub import api, engine, fixture, hubdb  # noqa: E402
from moneyhub.api import ApiError, Hub  # noqa: E402
from moneyhub.config import Config  # noqa: E402
from moneyhub.receipts import categorize, decode, identity, match, solve, taxrate, worker  # noqa: E402
from moneyhub.receipts import store as rstore  # noqa: E402
from moneyhub.source import MoneySource  # noqa: E402

MAGIC = b"\xff\xd8\xff\xe0"
RECONCILE = re.compile(r"""^INSERT INTO "settings" VALUES\('reconcile\.last',.*$""", re.M)


class FakePipeline(worker.Pipeline):

    def __init__(self):
        self.n = 0

    def _lines(self, path: Path):
        data = path.read_bytes()
        return json.loads(data[data.index(b"{"):])["lines"]

    def strip(self, path, mime):
        lines = self._lines(path)
        return b"\xff\xd8\xff\xdb" + json.dumps({"lines": lines}).encode(), lines

    def load_stored(self, path):
        return self._lines(path)

    def read(self, pixels, scan):
        self.n += 1
        return {"rapid": pixels} if self.n % 4 == 0 else {"rapid": pixels, "tess6": pixels}

    def release(self):
        pass

    def refused_types(self):
        return (ValueError,)


def grow(demo: Path, dest: Path, n: int, seed: int) -> dict:
    import receipt_fixture as fx
    copy_store(demo, dest)
    cfg = config_for(dest, Config)
    conn = rstore.open_store(cfg.hub_db)
    rng = random.Random(seed)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    texts = []
    for k in range(n):
        if k == n // 2:
            hubdb.set_setting(conn, decode.GRAMMAR_SETTING, "v2")
            worker.run(conn, cfg.data_dir, FakePipeline(), sleep=lambda s: None)
        lines = list(texts[rng.randrange(len(texts))]) if texts and rng.random() < 0.12 else fx.make_receipt(rng, k)[0]
        texts.append(lines)
        stamp = (now - timedelta(seconds=600)).isoformat()
        rid = conn.execute("INSERT INTO receipts(created_at, updated_at, status, source, session_id) VALUES(?,?,?,?,?)",
                           (stamp, stamp, "received", "camera", None)).lastrowid
        name = f"{rng.getrandbits(128):032x}.jpg"
        inbox = rstore.inbox_dir(cfg.data_dir)
        inbox.mkdir(mode=0o700, exist_ok=True)
        (inbox / name).write_bytes(MAGIC + json.dumps({"lines": lines}).encode())
        conn.execute("INSERT INTO receipt_files(receipt_id, seq, inbox_name, raw_sha256, mime, bytes, created_at) VALUES(?,?,?,?,?,?,?)",
                     (rid, 1, name, "0" * 64, "image/jpeg", 10, stamp))
    counts = worker.run(conn, cfg.data_dir, FakePipeline(), sleep=lambda s: None)
    made = 0
    rows = conn.execute("SELECT id, store, purchased_at, total_cents FROM receipts WHERE status='decoded' AND id > 10 ORDER BY id").fetchall()
    for r in rows:
        if not r["purchased_at"] or not r["total_cents"]:
            continue
        day = date.fromisoformat(r["purchased_at"][:10])
        store = (r["store"] or "generic").upper()
        pick = rng.random()
        offs = [rng.choice([0, 0, 1, -1, 5, -2, 6])]
        if pick < 0.15:
            offs.append(rng.choice([0, 2]))
        for j, off in enumerate(offs):
            name = f"{store} STORE #{rng.randrange(1000, 9999)}" if rng.random() < 0.85 else "SQ *POPUP MARKET"
            merchant = store.title() if rng.random() < 0.7 else None
            fixture.add_charge(cfg.money_db, f"txn_rich_{r['id']}_{j}", day + timedelta(days=off), r["total_cents"] / 100, name, merchant,
                               "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES", pending=1 if rng.random() < 0.15 else 0)
            made += 1
    conn.close()
    return {"worker": counts, "charges": made}


class Bin:
    def __init__(self, exe: str, db: Path, data: Path):
        env = {**os.environ, "MONEYHUB_TODAY": TODAY}
        self.p = subprocess.Popen([exe, "--db", str(db), "--data", str(data)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, env=env)

    def call(self, op: str, args: list, impact=None):
        self.p.stdin.write(json.dumps({"op": op, "args": args, "flush": True}, default=str) + "\n")
        self.p.stdin.flush()
        while True:
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError(f"receipts-db exited during {op}")
            msg = json.loads(line)
            if "call" in msg:
                self.p.stdin.write(json.dumps({"ok": impact}) + "\n")
                self.p.stdin.flush()
                continue
            return msg

    def close(self):
        self.p.stdin.close()
        self.p.wait(10)


def py_answer(fn):
    try:
        return {"ok": fn()}
    except ApiError as e:
        return {"err": "ApiError", "status": e.status, "message": e.message}
    except sqlite3.Error:
        return {"err": "sqlite3.Error"}
    except Exception as e:
        return {"err": type(e).__name__}


class Run:
    def __init__(self, template: Path, work: Path, exe: str):
        self.sa, self.sb = copy_store(template, work / "a"), copy_store(template, work / "b")
        time.sleep(1.1)
        self.window = Window()
        self.hub = Hub(config_for(self.sa, Config))
        self.conn = self.hub.hub
        self.bin = Bin(exe, self.sb / "hub" / "hub.sqlite", self.sb / "hub")
        self.stats = {"ops": 0, "reads": 0, "writes": 0, "answer_diffs": 0, "store_checks": 0, "store_diffs": 0, "errors_compared": 0}
        self.diffs: list[dict] = []
        self.cover: dict[str, dict] = {}
        self.imp = None
        real = api._impact

        def record(*a, **k):
            self.imp = real(*a, **k)
            return self.imp
        api._impact = record

    def norm(self, v):
        return json.loads(unrandom(json.dumps(self.window.scrub(json.loads(json.dumps(v, default=str))), ensure_ascii=False)))

    def op(self, name: str, args: list, py_fn, write: bool = False, fix=None, tag=None):
        self.stats["ops"] += 1
        self.stats["writes" if write else "reads"] += 1
        self.imp = None
        a = py_answer(py_fn)
        b = self.bin.call(name, args, self.imp)
        if fix and "ok" in b:
            b = fix(b)
        if b.get("err") == "sqlite3.Error":
            b = {"err": "sqlite3.Error"}
        if "err" in a:
            self.stats["errors_compared"] += 1
        cov = self.cover.setdefault(name, {})
        tag = (f"{tag} " if tag else "") + ("ok" if "ok" in a else f"{a.get('status', a['err'])} {a.get('message', '')}".strip())
        if name == "receipt_upload" and "ok" in a:
            tag += f" photos={a['ok']['photos']}"
        if name == "match_run_job" and "ok" in a:
            for k in a["ok"]:
                cov[k] = cov.get(k, 0) + a["ok"][k]
        cov[tag] = cov.get(tag, 0) + 1
        na, nb = self.norm(a), self.norm(b)
        ca, cb = json.dumps(na, ensure_ascii=False), json.dumps(nb, ensure_ascii=False)
        if ca != cb:
            self.stats["answer_diffs"] += 1
            self.diffs.append({"op": name, "args": [x for x in json.loads(json.dumps(args, default=str)) if len(json.dumps(x)) < 200], "at": first_diff(na, nb),
                               "python": ca[:600], "rust": cb[:600]})
        if write:
            self.check_store(name)
        return a

    def check_store(self, name: str):
        self.stats["store_checks"] += 1
        da, db = (RECONCILE.sub("", dump(s / "hub" / "hub.sqlite", self.window)) for s in (self.sa, self.sb))
        ta, tb = file_tree(self.sa / "hub", self.window), file_tree(self.sb / "hub", self.window)
        if da != db or ta != tb:
            self.stats["store_diffs"] += 1
            la, lb = da.splitlines(), db.splitlines()
            first = next((k for k, (x, y) in enumerate(zip(la, lb)) if x != y), min(len(la), len(lb)))
            self.diffs.append({"op": name, "store": "dump" if da != db else "files",
                               "python": (la[first] if first < len(la) else "<end>")[:400],
                               "rust": (lb[first] if first < len(lb) else "<end>")[:400],
                               "files": [x for x in ta if x not in tb][:3] + [x for x in tb if x not in ta][:3]})
            self.resync()

    def resync(self):
        self.bin.close()
        self.hub.close()
        copy_store(self.sa, self.sb)
        self.hub = Hub(config_for(self.sa, Config))
        self.conn = self.hub.hub
        self.bin = Bin(self.bin.p.args[0], self.sb / "hub" / "hub.sqlite", self.sb / "hub")

    def tax_rows(self):
        return hubdb.rows(self.conn, "SELECT * FROM taxonomy ORDER BY sort, label")

    def view(self):
        d = self.hub.data()
        return {"txns": d["txns"], "accounts": d["accounts"], "bank_amounts": d["bank_amounts"]}

    def overlaid(self):
        tax = hubdb.load_taxonomy(self.conn)
        src = MoneySource(self.hub.cfg.money_db)
        try:
            raw = src.transactions()
        finally:
            src.close()
        merchants = {r["merchant_key"]: r for r in hubdb.rows(self.conn, "SELECT * FROM merchants")}
        overrides = {r["transaction_id"]: r for r in hubdb.rows(self.conn, "SELECT * FROM txn_overrides")}
        rules = hubdb.rows(self.conn, "SELECT * FROM rules ORDER BY id")
        return engine.apply_overlays(raw, merchants, overrides, rules, tax)

    def bank(self):
        return self.hub._bank(hubdb.load_taxonomy(self.conn))

    def open_checks(self):
        return {i["key"]: i for i in self.hub.checks()["items"]}

    def ids(self):
        return [r[0] for r in self.conn.execute("SELECT id FROM receipts ORDER BY id")]

    def reads(self):
        tax = hubdb.load_taxonomy(self.conn)
        view, trows = self.view(), self.tax_rows()
        for rid in self.ids() + [999999]:
            self.op("receipt", [rid, view, trows], lambda: self.hub.receipt(rid))
            for q in ({}, {"seq": "2"}, {"seq": "x"}, {"seq": "99999999999999999999"}):
                self.op("receipt_photo", [rid, q], lambda: self.photo(rid, q), fix=lambda b: {"ok": self.photo_b(b["ok"])})
            self.op("identity", [rid], lambda: self.identity(rid))
        self.op("match_checks", [view, trows], lambda: self.hub._match_checks(self.hub.data()))
        self.op("receipt_checks", [trows], lambda: self.hub._receipt_checks(tax))
        for lim in ("", "1", "3", "0", "-5", "500", "abc", " 7 ", "1_0", "٣", "+2", "_1"):
            self.op("receipts", [{"limit": lim}], lambda: self.hub.receipts({"limit": lim}))
        self.op("receipts", [{}], lambda: self.hub.receipts({}))
        self.op("receipt_tokens", [], lambda: self.hub.receipt_tokens())
        self.op("receipt_token", ["nope"], lambda: self.hub.receipt_token("nope"))
        rid = self.ids()[0]
        for m, path in (("GET", "/api/receipts"), ("get", "/api/receipts"), ("POST", "/api/receipts"), ("GET", "/api/receipts/tokens"),
                        ("DELETE", "/api/receipts/tokens"), ("GET", "/api/receipts/tokens/1/revoke"), ("GET", f"/api/receipts/{rid}"),
                        ("GET", "/api/receipts/١"), ("GET", f"/api/receipts/{rid}/photo"), ("GET", f"/api/receipts/{rid}/delete"),
                        ("GET", "/api/receipts/x"), ("GET", "/api/receipts/1234567890123"), ("GET", "/api/receipts/1/"),
                        ("PATCH", f"/api/receipts/{rid}"), ("GET", "/api/receipts/nope/photo")):
            self.route(m, path, {"limit": "2"}, {}, view, trows)

    def route(self, m, path, q, body, view, trows, write=False):
        def py():
            st, obj = self.hub._receipts_route(m.upper(), path, q, body)
            if isinstance(obj, tuple):
                obj = {"ctype": obj[0], "sha": hashlib.sha256(obj[1]).hexdigest()}
            return [st, obj]

        def fix(b):
            st, obj = b["ok"]
            return {"ok": [st, self.photo_b(obj["photo"]) if "photo" in obj else obj]}
        self.op("route", [m, path, q, body, view, trows], py, write=write, fix=fix, tag=f"{m} {path.split('/')[-1][:8]}")

    def photo(self, rid, q):
        ctype, body = self.hub.receipt_photo(rid, q)
        return {"ctype": ctype, "sha": hashlib.sha256(body).hexdigest()}

    def photo_b(self, rel):
        return {"ctype": "image/jpeg", "sha": hashlib.sha256((self.sb / "hub" / rel).read_bytes()).hexdigest()}

    def identity(self, rid):
        r = self.conn.execute("SELECT * FROM receipts WHERE id=?", (rid,)).fetchone()
        if r is None:
            raise TypeError("no row")
        n = self.conn.execute("SELECT count(*) FROM receipt_items WHERE receipt_id=?", (rid,)).fetchone()[0]
        key, kind = identity.identity_key(r["store"], r["store_number"], r["txn_number"], r["purchased_at"], r["total_cents"], n)
        alias = identity.txn_alias(r["store"], r["store_number"], r["txn_number"]) if r["store"] is not None and r["txn_number"] else None
        dup = list(identity.find_duplicate(self.conn, rid, key, kind, alias, r["store"] or "", r["txn_number"], r["purchased_at"] or "",
                                           r["total_cents"] or 0, identity._lines(self.conn, rid))) if key else None
        return {"key": key, "kind": kind, "alias": alias, "dup": dup}

    def passes(self, tag: str):
        trows = self.tax_rows()
        txns = self.overlaid()
        self.op("categorize_run_all", [trows, txns], lambda: categorize.run_all(self.conn, self.hub.cfg.money_db), write=True)
        self.op("categorize_run_all", [trows, None], lambda: categorize.run_all(self.conn, None), write=True)
        bank = match.bank_view(self.conn, self.hub.cfg.money_db, hubdb.load_taxonomy(self.conn))
        self.op("match_run_job", [trows, bank], lambda: match.run_job(self.conn, self.hub.cfg.money_db), write=True)

    def solve_checks(self, rng: random.Random, n: int):
        import receipt_fixture as fx
        for k in range(n):
            lines = fx.make_receipt(rng, 1000 + k)[0]
            if rng.random() < 0.3:
                lines = [ln for ln in lines if rng.random() > 0.15]
            shots = [{"rapid": lines, "tess6": lines}] if rng.random() < 0.7 else [{"rapid": lines}]
            grammar = rng.choice([None, "v1", "v2"])
            mem = rng.choice([None, {}, {"walmart:x": {"7": 2}}])

            def py():
                res = decode.decode(shots, grammar, mem)
                return {"checks": solve.checks(res), "memory": taxrate.remember(mem or {}, f"{res.template}:x", res.taxes, res.rate_source)}
            self.op("solve_checks", [shots, grammar, mem], py)

    def writes(self, rng: random.Random, n: int):
        for _ in range(n):
            kind = rng.choice(["mint", "mint", "revoke", "quota", "upload", "upload", "upload", "delete", "rule", "item", "item", "item",
                               "receipt", "receipt", "receipt", "receipt", "keep_user", "age", "age", "uses", "charge", "charge", "user", "scenario", "scenario", "route"])
            getattr(self, "w_" + kind)(rng)

    def tokens(self):
        return [r[0] for r in self.conn.execute("SELECT id FROM device_tokens ORDER BY id")]

    def w_mint(self, rng):
        label = rng.choice(["phone", "  ", "", "iPad shortcut", "x" * 60, None, 5, " spaced "])
        body = {} if label is None else {"label": label}
        self.op("mint_receipt_token", [body], lambda: self.hub.mint_receipt_token(body), write=True)

    def w_revoke(self, rng):
        tid = rng.choice(self.tokens() + [0, 424242])
        self.op("revoke_receipt_token", [tid], lambda: self.hub.revoke_receipt_token(tid), write=True)

    def w_quota(self, rng):
        tid = rng.choice(self.tokens() + [None, None, 31337])
        self.op("receipt_upload_allowed", [tid], lambda: self.hub.receipt_upload_allowed(tid), write=True)

    def w_uses(self, rng):
        if rng.random() < 0.5 and self.tokens():
            sql = f"UPDATE device_tokens SET uses_today={rng.choice([28, 29, 30, 5])}, day='{rng.choice([TODAY, '2026-10-23'])}' WHERE id={rng.choice(self.tokens())}"
        else:
            sql = (f"INSERT INTO settings(key, value) VALUES('receipts.cookie_uploads', '{{\"day\": \"{rng.choice([TODAY, '2026-10-01'])}\", "
                   f"\"n\": {rng.choice([198, 199, 200, 3])}}}') ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        self.op("sql", [sql], lambda: self.conn.executescript(sql) and None, write=True)

    def w_age(self, rng):
        secs = rng.choice([30, 170, 190, 600])
        stamp = (datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=secs)).isoformat()
        sql = f"UPDATE receipt_files SET created_at='{stamp}' WHERE receipt_id IN (SELECT id FROM receipts WHERE status='received')"
        self.op("sql", [sql], lambda: self.conn.executescript(sql) and None, write=True)

    def w_upload(self, rng):
        tid = rng.choice(self.tokens() + [None, None, None])
        session = rng.choice([None, "", "s1", "s1", "s2", "s3"])
        mime = rng.choice(["image/jpeg", "image/png", "application/pdf", "image/heic"])
        body = MAGIC + secrets.token_bytes(24)
        tmp = secrets.token_hex(16) + ".part"
        for s in (self.sa, self.sb):
            d = s / "hub" / rstore.INBOX
            d.mkdir(mode=0o700, exist_ok=True)
            (d / tmp).write_bytes(body)
            os.chmod(d / tmp, 0o600)
        sha = hashlib.sha256(body).hexdigest()
        args = [tmp, mime, len(body), sha, tid, session]
        self.op("receipt_upload", args, lambda: self.hub.receipt_upload(tmp, mime, len(body), sha, tid, session), write=True)

    def w_delete(self, rng):
        rid = rng.choice(self.ids() + [999999])
        self.op("delete_receipt", [rid], lambda: self.hub.delete_receipt(rid), write=True)

    def w_rule(self, rng):
        it = self.conn.execute("SELECT i.*, r.store FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id ORDER BY random() LIMIT 1").fetchone()
        if not it:
            return
        cat = rng.choice(self.cats())
        key = categorize.line_key(dict(it))
        scope, store = rng.choice([("name", ""), ("store_name", it["store"] or "generic"), ("upc", "")])
        if scope == "upc":
            key = it["upc"] or "000000000000"
        stamp = "2026-10-01T00:00:00+00:00"
        sql = (f"INSERT OR REPLACE INTO item_rules(scope, store, key, category, created_at, source) VALUES("
               f"'{scope}', '{store.replace(chr(39), chr(39) * 2)}', '{key.replace(chr(39), chr(39) * 2)}', '{cat}', '{stamp}', 'user')")
        self.op("sql", [sql], lambda: self.conn.executescript(sql) and None, write=True)
        self.passes("rule")

    def cats(self):
        return [r[0] for r in self.conn.execute("SELECT id FROM taxonomy ORDER BY sort, label")] + ["no-such-cat"]

    def fb_inputs(self):
        tax = hubdb.load_taxonomy(self.conn)
        return [self.tax_rows(), self.open_checks(), self.hub.data()["txns"], self.hub._bank(tax)]

    def with_checks(self, b):
        c = self.hub.checks()
        return {"ok": {**b["ok"], "remaining_checks": c["count"], "progress": c["progress"]}}

    def w_item(self, rng):
        it = self.conn.execute("SELECT i.receipt_id, i.line FROM receipt_items i JOIN receipts r ON r.id=i.receipt_id "
                               "WHERE r.status IN ('decoded','linked','pending_hint','asked','unmatched') ORDER BY random() LIMIT 1").fetchone()
        if not it or rng.random() < 0.1:
            it = self.conn.execute("SELECT receipt_id, line FROM receipt_items ORDER BY random() LIMIT 1").fetchone() or (999999, 1)
        rid, line = it[0], it[1]
        cats = [r[0] for r in self.conn.execute("SELECT id FROM taxonomy WHERE NOT coalesce(archived, 0) ORDER BY sort, label")]
        body = {"target": "item", "id": rng.choice([f"{rid}:{line}"] * 12 + ["bad", f"{rid}:x", 7, f"{rid}:99"]),
                "scope": rng.choice(["this", "store", "everywhere", "store", "this", "everywhere", "nope"]),
                "category": rng.choice(cats[:12] * 3 + self.cats())}
        if rng.random() < 0.3:
            body["check_key"] = rng.choice([f"receipt:{rid}", f"receipt:{rid}", "receipt:1", "match:1"])
        self.op("feedback_item", [body] + self.fb_inputs(), lambda: self.hub.feedback_item(body), write=True, fix=self.with_checks,
                tag=body["scope"])

    def w_receipt(self, rng):
        st = dict(self.conn.execute("SELECT id, status FROM receipts").fetchall())
        rid = rng.choice(self.ids() + [999999])
        if rng.random() < 0.8:
            want = rng.choice(["asked", "asked", "linked", "pending_hint", "duplicate", "decoded", "unmatched"])
            pool = [k for k, v in st.items() if v == want]
            rid = rng.choice(pool) if pool else rid
        links = {r[0]: r[1] for r in self.conn.execute("SELECT transaction_id, state FROM receipt_links WHERE receipt_id=?", (rid,))}
        bank = self.bank()
        total = (self.conn.execute("SELECT total_cents FROM receipts WHERE id=?", (rid,)).fetchone() or [0])[0] or 0
        same = [k for k, t in bank.items() if t["amount_cents"] == -total]
        status = st.get(rid)
        if status == "asked":
            action = rng.choice(["link", "link", "keep_mine", "none", "none", "unlink"])
        elif status in ("linked", "pending_hint"):
            action = rng.choice(["unlink", "unlink", "link", "none"])
        elif status == "duplicate":
            action = rng.choice(["keep_photo", "keep_photo", "link"])
        else:
            action = rng.choice(["link", "link", "none", "keep_photo", "bogus", None])
        tid = None
        if action in ("link", "keep_mine", "bogus"):
            asked = [k for k, s in links.items() if s == "asked"]
            tid = rng.choice((asked * 3 + same * 2 + list(links) + list(bank)[:2]) or ["txn_none"])
        if rng.random() < 0.05:
            tid = rng.choice(list(links) + ["x"]) if tid is None else None
        body = {"target": "receipt", "id": f"{rid}:{tid}" if tid else str(rid)}
        if action is not None:
            body["action"] = action
        if rng.random() < 0.25:
            body["check_key"] = rng.choice([f"match:{rid}", f"match:{rid}", "match:2"])
        if rng.random() < 0.03:
            body["scope"] = "this"
        self.op("feedback_receipt", [body] + self.fb_inputs(), lambda: self.hub.feedback_receipt(body), write=True, fix=self.with_checks,
                tag=action)

    def w_charge(self, rng):
        money = self.hub.cfg.money_db
        c = sqlite3.connect(money)
        try:
            rows = c.execute("SELECT transaction_id, pending, amount_cents / 100.0, date, name, merchant_name FROM transactions WHERE transaction_id LIKE 'txn_rich_%' "
                             "OR transaction_id IN (SELECT transaction_id FROM transactions ORDER BY date DESC LIMIT 40)").fetchall()
        finally:
            c.close()
        if not rows:
            return
        move = rng.choice(["post", "post", "vanish", "vanish", "new"])
        held = {r[0]: r[1] for r in self.conn.execute("SELECT transaction_id, state FROM receipt_links")}
        pref = [r for r in rows if (r[1] and held.get(r[0]) == "pending_hint")] if move == "post" else \
            [r for r in rows if held.get(r[0]) in ("linked", "asked", "pending_hint", "rejected")] if move == "vanish" else []
        tid, pending, amount, day, name, merchant = rng.choice(pref if pref and rng.random() < 0.8 else rows)
        new = f"txn_post_{rng.getrandbits(32):08x}"
        for s in (self.sa, self.sb):
            db = s / "money.sqlite"
            if move == "vanish":
                c = sqlite3.connect(db)
                c.execute("DELETE FROM transactions WHERE transaction_id=?", (tid,))
                c.commit()
                c.close()
            else:
                d = date.fromisoformat(day) + timedelta(days=rng.choice([0, 1]) if move == "post" else rng.choice([-1, 2, 5]))
                fixture.add_charge(db, new, d, amount, name, merchant, "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES",
                                   pending_id=tid if move == "post" and pending else None)
        self.passes(move)

    def w_user(self, rng):
        bank = self.bank()
        live = [r[0] for r in self.conn.execute("SELECT transaction_id FROM receipt_links WHERE state IN ('asked','linked','pending_hint')")]
        pool = [k for k in live if k in bank] or list(bank)
        if not pool:
            return
        tid = rng.choice(pool)
        cats = [r[0] for r in self.conn.execute("SELECT id FROM taxonomy WHERE NOT coalesce(archived, 0) AND parent_id IS NOT NULL ORDER BY sort, label")]
        stamp = "2026-10-02T00:00:00+00:00"
        amount = abs(bank[tid]["amount_cents"])
        if rng.random() < 0.6:
            sql = (f"INSERT INTO txn_overrides(transaction_id, category, updated_at) VALUES('{tid}', '{rng.choice(cats)}', '{stamp}') "
                   f"ON CONFLICT(transaction_id) DO UPDATE SET category=excluded.category")
        else:
            a = amount // 3
            sql = (f"DELETE FROM txn_splits WHERE transaction_id='{tid}' AND source != 'receipt'; "
                   f"INSERT OR IGNORE INTO txn_splits(transaction_id, part, category, amount_cents, created_at, source) VALUES"
                   f"('{tid}', 1, '{rng.choice(cats)}', {a}, '{stamp}', 'user'), ('{tid}', 2, '{rng.choice(cats)}', {amount - a}, '{stamp}', 'user')")
        self.op("sql", [sql], lambda: self.conn.executescript(sql) and None, write=True)
        if rng.random() < 0.5:
            self.passes("user")

    def w_scenario(self, rng):
        r = self.conn.execute("SELECT id, store, purchased_at, total_cents FROM receipts WHERE status IN ('decoded','unmatched') "
                              "AND store IS NOT NULL AND store != 'generic' AND total_cents > 0 ORDER BY random() LIMIT 1").fetchone()
        if not r:
            return
        tid = f"txn_user_{rng.getrandbits(32):08x}"
        day = date.fromisoformat(r["purchased_at"][:10])
        for s in (self.sa, self.sb):
            fixture.add_charge(s / "money.sqlite", tid, day, r["total_cents"] / 100, r["store"].upper() + " #1", r["store"].title(),
                               "GENERAL_MERCHANDISE", "GENERAL_MERCHANDISE_SUPERSTORES")
        cats = [c[0] for c in self.conn.execute("SELECT id FROM taxonomy WHERE NOT coalesce(archived, 0) AND parent_id IS NOT NULL "
                                                "ORDER BY sort, label")]
        stamp = "2026-10-03T00:00:00+00:00"
        a = r["total_cents"] // 2
        if rng.random() < 0.5:
            sql = f"INSERT INTO txn_overrides(transaction_id, category, updated_at) VALUES('{tid}', '{rng.choice(cats)}', '{stamp}')"
        else:
            sql = (f"INSERT INTO txn_splits(transaction_id, part, category, amount_cents, created_at, source) VALUES"
                   f"('{tid}', 1, '{rng.choice(cats)}', {a}, '{stamp}', 'user'), "
                   f"('{tid}', 2, '{rng.choice(cats)}', {r['total_cents'] - a}, '{stamp}', 'user')")
        self.op("sql", [sql], lambda: self.conn.executescript(sql) and None, write=True)
        self.passes("scenario")
        rid = r["id"]
        body = {"target": "receipt", "id": f"{rid}:{tid}", "action": rng.choice(["keep_mine", "link", "link"])}
        self.op("feedback_receipt", [body] + self.fb_inputs(), lambda: self.hub.feedback_receipt(body), write=True,
                fix=self.with_checks, tag=body["action"])
        if rng.random() < 0.5:
            body2 = {"target": "receipt", "id": str(rid), "action": "unlink"}
            self.op("feedback_receipt", [body2] + self.fb_inputs(), lambda: self.hub.feedback_receipt(body2), write=True,
                    fix=self.with_checks, tag="unlink")
        self.passes("scenario")

    def w_route(self, rng):
        rid = rng.choice(self.ids() + [999999])
        tid = rng.choice(self.tokens() + [77])
        m, path, body = rng.choice([("POST", "/api/receipts/tokens", {"label": rng.choice(["r", "", " x "])}),
                                    ("POST", f"/api/receipts/{rid}/delete", {}), ("POST", f"/api/receipts/tokens/{tid}/revoke", {})])
        self.route(m, path, {}, body, self.view(), self.tax_rows(), write=True)

    def w_keep_user(self, rng):
        row = self.conn.execute("SELECT receipt_id, transaction_id FROM receipt_links WHERE state='linked' ORDER BY random() LIMIT 1").fetchone()
        if not row:
            return
        rid, tid = row

        def py():
            with self.hub.lock:
                self.conn.execute("BEGIN IMMEDIATE")
                self.hub._keep_user(rid, tid)
                self.conn.execute("COMMIT")
        self.op("keep_user", [rid, tid], py, write=True)
        self.passes("keep_user")

    def close(self):
        self.bin.close()
        self.hub.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bin", required=True)
    ap.add_argument("--work", default=None, help="scratch dir under /tmp (default: a new one)")
    ap.add_argument("--rich", type=int, default=40, help="generated receipts added to the demo (0: the demo alone)")
    ap.add_argument("--writes", type=int, default=300)
    ap.add_argument("--solve", type=int, default=200)
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    work = Path(a.work or tempfile.mkdtemp(prefix="c2db-", dir="/tmp"))
    if not str(work.resolve()).startswith("/tmp/"):
        raise SystemExit("scratch stores live under /tmp only")
    work.mkdir(parents=True, exist_ok=True)
    demo = work / "demo"
    if not (demo / "hub" / "hub.sqlite").exists():
        build_demo(demo)
    template, grown = demo, None
    if a.rich:
        template = work / "rich"
        grown = grow(demo, template, a.rich, a.seed)
    Hub(config_for(template, Config)).close()
    rng = random.Random(a.seed)
    run = Run(template, work, a.bin)
    t0 = time.time()
    try:
        run.check_store("start")
        run.reads()
        run.passes("first")
        for rid in run.ids():
            run.op("identity", [rid], lambda: run.identity(rid))
        run.reads()
        run.solve_checks(rng, a.solve)
        run.writes(rng, a.writes)
        run.passes("last")
        run.reads()
        run.check_store("end")
    finally:
        run.close()
    out = {"template": str(template), "grown": grown, "receipts": len(run.ids()) if False else None, **run.stats,
           "seconds": round(time.time() - t0, 1), "coverage": run.cover, "diffs": run.diffs[:50]}
    out.pop("receipts")
    print(json.dumps({k: v for k, v in out.items() if k not in ("diffs", "coverage")}))
    for d in run.diffs[:5]:
        print(json.dumps(d, ensure_ascii=False)[:1200])
    if a.out:
        Path(a.out).write_text(json.dumps(out, indent=1, ensure_ascii=False))
    return 1 if run.stats["answer_diffs"] or run.stats["store_diffs"] else 0


if __name__ == "__main__":
    sys.exit(main())
