from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import socket
import sqlite3
import stat
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from moneyhub_oss import api as apimod, fixture, hubdb
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from moneyhub_oss.receipts import store as rstore, upload as rupload
from moneyhub_oss.server import make_server, route_template
from tests.test_api import AS_OF

ROOT = Path(__file__).resolve().parent.parent
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(range(256)) * 4
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 600
PDF = b"%PDF-1.7\n" + b"0" * 600
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 600


class ReceiptServer(unittest.TestCase):
    receipts = True
    no_auth = True
    pin = "4242"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.money_db = root / "money.sqlite"
        fixture.build(cls.money_db, AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cls.cfg = Config(bank_db=cls.money_db, data_dir=root / "hub", pin=None if cls.no_auth else cls.pin,
                         no_auth=cls.no_auth, bind="127.0.0.1", port=0, receipts=cls.receipts, receipts_min_free_mb=1)
        cls.srv = make_server(cls.cfg)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.money_bytes = cls.money_db.read_bytes()
        cls.cookie = None

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def tearDown(self):
        self.assertEqual(self.money_db.read_bytes(), self.money_bytes, "money store changed")

    @property
    def inbox(self) -> Path:
        return self.cfg.data_dir / rstore.INBOX

    def req(self, method, path, body=None, headers=None, raw: bytes | None = None, ctype: str | None = None, csrf=True):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"Sec-Fetch-Site": "same-origin"} if csrf else {}
        if self.cookie:
            h["Cookie"] = self.cookie
        data = None
        if raw is not None:
            data = raw
            h["Content-Type"] = "image/jpeg" if ctype is None else ctype
        elif body is not None:
            data = json.dumps(body)
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        ct = r.getheader("Content-Type") or ""
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, (json.loads(out) if ct.startswith("application/json") else out), hdrs

    def upload(self, data=JPEG, ctype="image/jpeg", session=None, token=None, csrf=True):
        path = "/api/receipts/upload" + (f"?session={session}" if session else "")
        headers = {"Authorization": f"Bearer {token}"} if token else None
        return self.req("POST", path, raw=data, ctype=ctype, headers=headers, csrf=csrf and not token)

    def mint(self, label="phone"):
        st, tok, _ = self.req("POST", "/api/receipts/tokens", {"label": label})
        self.assertEqual(st, 201, tok)
        return tok

    def leftovers(self) -> list[str]:
        return sorted(p.name for p in self.inbox.iterdir()) if self.inbox.exists() else []

    def db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.cfg.hub_db, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn


class Upload(ReceiptServer):
    def test_each_allowed_type_is_received_and_named_by_a_random_id(self):
        for data, ctype, ext in ((JPEG, "image/jpeg", "jpg"), (PNG, "image/png", "png"), (PDF, "application/pdf", "pdf"), (HEIC, "image/heic", "heic")):
            before = set(self.leftovers())
            st, res, _ = self.upload(data, ctype)
            self.assertEqual((st, res["status"]), (201, "received"), res)
            new = set(self.leftovers()) - before
            self.assertEqual(len(new), 1)
            name = new.pop()
            self.assertRegex(name, rf"^[0-9a-f]{{32}}\.{ext}$")
            self.assertEqual((self.inbox / name).read_bytes(), data)
            with self.db() as conn:
                f = conn.execute("SELECT * FROM receipt_files WHERE receipt_id=?", (res["id"],)).fetchone()
                r = conn.execute("SELECT * FROM receipts WHERE id=?", (res["id"],)).fetchone()
            self.assertEqual((f["mime"], f["bytes"], f["raw_sha256"], f["inbox_name"], f["sha256"]),
                             (ctype, len(data), hashlib.sha256(data).hexdigest(), name, None))
            self.assertEqual((r["status"], r["source"]), ("received", "camera"))
        self.assertFalse([n for n in self.leftovers() if n.endswith(".part")])

    def test_type_allowlist_and_magic_mismatch_are_415_and_leave_nothing(self):
        before = self.leftovers()
        for data, ctype in ((JPEG, "text/plain"), (JPEG, "image/gif"), (JPEG, "image/jpg"), (JPEG, "application/octet-stream"), (JPEG, ""),
                            (PNG, "image/jpeg"), (JPEG, "image/png"), (b"<html>" + b"x" * 100, "application/pdf"), (JPEG, "image/heic"),
                            (b"\x00\x00\x00\x18ftypisom" + b"\x00" * 50, "image/heic"), (b"\xff\xd8", "image/jpeg")):
            st, res, _ = self.upload(data, ctype)
            self.assertEqual(st, 415, (ctype, res))
        self.assertEqual(self.leftovers(), before)

    def test_over_15_mb_is_413_before_a_byte_is_stored(self):
        before = self.leftovers()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall((f"POST /api/receipts/upload HTTP/1.1\r\nHost: localhost\r\nContent-Type: image/jpeg\r\nSec-Fetch-Site: same-origin\r\n"
                   f"Content-Length: {rupload.MAX_BYTES + 1}\r\n\r\n").encode() + JPEG)
        head = s.recv(4096).decode("latin-1")
        s.close()
        self.assertTrue(head.startswith("HTTP/1.1 413"), head[:40])
        self.assertEqual(self.leftovers(), before)
        big = JPEG + b"\x00" * (rupload.MAX_BYTES - len(JPEG))
        st, res, _ = self.upload(big)
        self.assertEqual(st, 201, res)
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT bytes FROM receipt_files WHERE receipt_id=?", (res["id"],)).fetchone()[0], rupload.MAX_BYTES)

    def test_a_cut_short_upload_leaves_nothing(self):
        before = self.leftovers()
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /api/receipts/upload HTTP/1.1\r\nHost: localhost\r\nContent-Type: image/jpeg\r\nSec-Fetch-Site: same-origin\r\n"
                  b"Content-Length: 5000\r\n\r\n" + JPEG[:200])
        s.shutdown(socket.SHUT_WR)
        s.recv(4096)
        s.close()
        for _ in range(50):
            if self.leftovers() == before:
                break
            threading.Event().wait(0.05)
        self.assertEqual(self.leftovers(), before)

    def test_507_when_free_disk_is_under_the_threshold(self):
        before = self.leftovers()
        with mock.patch.object(self.cfg, "receipts_min_free_mb", 10**12):
            st, res, _ = self.upload()
        self.assertEqual((st, res["error"]), (507, "server storage nearly full"))
        self.assertEqual(self.leftovers(), before)

    def test_cookie_upload_needs_sec_fetch_site_same_origin(self):
        self.assertEqual(self.upload(csrf=False)[0], 403)
        for site in ("cross-site", "same-site", "none"):
            self.assertEqual(self.req("POST", "/api/receipts/upload", raw=JPEG, headers={"Sec-Fetch-Site": site})[0], 403, site)
        self.assertEqual(self.upload()[0], 201)

    def test_no_length_or_chunked_or_empty_is_refused(self):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall(b"POST /api/receipts/upload HTTP/1.1\r\nHost: localhost\r\nContent-Type: image/jpeg\r\nSec-Fetch-Site: same-origin\r\n"
                  b"Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n")
        self.assertTrue(s.recv(4096).startswith(b"HTTP/1.1 411"))
        s.close()
        self.assertEqual(self.upload(b"")[0], 400)
        self.assertEqual(self.upload(session="bad%21x")[0], 400)

    def test_inbox_is_0700_files_and_marker_0600(self):
        st, res, _ = self.upload()
        self.assertEqual(st, 201)
        self.assertEqual(stat.S_IMODE(self.inbox.stat().st_mode), 0o700)
        for p in self.inbox.iterdir():
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p.name)
        marker = self.cfg.data_dir / rstore.MARKER
        self.assertTrue(marker.is_file())
        self.assertEqual(stat.S_IMODE(marker.stat().st_mode), 0o600)

    def test_multi_shot_joins_one_receipt_within_3_minutes(self):
        st, a, _ = self.upload(session="s-one")
        st2, b, _ = self.upload(PNG, "image/png", session="s-one")
        self.assertEqual((st, st2, a["id"], b["photos"]), (201, 201, b["id"], 2))
        other = self.upload(session="s-two")[1]
        self.assertNotEqual(other["id"], a["id"])
        alone = self.upload()[1]
        self.assertNotEqual(alone["id"], a["id"])
        with self.db() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT seq FROM receipt_files WHERE receipt_id=? ORDER BY seq", (a["id"],))], [1, 2])
            old = (datetime.now(timezone.utc) - timedelta(minutes=4)).replace(microsecond=0).isoformat()
            conn.execute("UPDATE receipt_files SET created_at=? WHERE receipt_id=?", (old, a["id"]))
        later = self.upload(session="s-one")[1]
        self.assertNotEqual(later["id"], a["id"])
        self.assertEqual(later["photos"], 1)
        for _ in range(rapimax()):
            self.upload(session="s-three")
        self.assertEqual(self.upload(session="s-three")[0], 409)

    def test_cookie_uploads_share_one_generous_daily_cap(self):
        hub = self.srv.app.hub
        with hub.lock:
            hubdb.set_setting(hub.hub, "receipts.cookie_uploads", json.dumps({"day": AS_OF.isoformat(), "n": apimod.RECEIPT_COOKIE_DAY_LIMIT}))
            hub._bump()
        try:
            before = self.leftovers()
            self.assertEqual(self.upload()[0], 429)
            self.assertEqual(self.leftovers(), before)
        finally:
            with hub.lock:
                hubdb.set_setting(hub.hub, "receipts.cookie_uploads", json.dumps({"day": AS_OF.isoformat(), "n": 0}))


def rapimax() -> int:
    return apimod.RECEIPT_MAX_SHOTS


class Tokens(ReceiptServer):
    def test_mint_shows_once_stores_only_a_hash_and_lists_without_it(self):
        tok = self.mint("my phone")
        raw = tok["token"]
        self.assertTrue(raw.startswith("mhr_"))
        self.assertGreaterEqual(len(raw) - 4, 32)
        st, lst, _ = self.req("GET", "/api/receipts/tokens")
        item = next(i for i in lst["items"] if i["id"] == tok["id"])
        self.assertEqual(item["label"], "my phone")
        self.assertNotIn(raw, json.dumps(lst))
        self.assertFalse({"token", "token_hash"} & set(item))
        with self.db() as conn:
            h = conn.execute("SELECT token_hash FROM device_tokens WHERE id=?", (tok["id"],)).fetchone()[0]
        self.assertEqual(h, hashlib.sha256(raw.encode()).hexdigest())
        for f in self.cfg.data_dir.glob("hub.sqlite*"):
            self.assertNotIn(raw.encode(), f.read_bytes(), f.name)
        self.assertEqual(self.req("POST", "/api/receipts/tokens", {})[0], 400)
        self.assertEqual(self.req("POST", "/api/receipts/tokens", {"label": 5})[0], 400)

    def test_token_upload_skips_sec_fetch_site_and_counts_as_token(self):
        tok = self.mint()
        st, res, _ = self.upload(token=tok["token"])
        self.assertEqual(st, 201, res)
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT source FROM receipts WHERE id=?", (res["id"],)).fetchone()[0], "token")
            row = conn.execute("SELECT uses_today, day, last_used_at FROM device_tokens WHERE id=?", (tok["id"],)).fetchone()
        self.assertEqual((row["uses_today"], row["day"]), (1, AS_OF.isoformat()))
        self.assertTrue(row["last_used_at"])

    def test_bad_and_revoked_tokens_are_401(self):
        tok = self.mint()
        before = self.leftovers()
        for auth in ("Bearer nope", "Bearer ", "Basic abc", tok["token"], f"Bearer {tok['token']}x"):
            self.assertEqual(self.req("POST", "/api/receipts/upload", raw=JPEG, headers={"Authorization": auth}, csrf=False)[0], 401, auth)
        st, rv, _ = self.req("POST", f"/api/receipts/tokens/{tok['id']}/revoke", {})
        self.assertEqual(st, 200, rv)
        self.assertTrue(rv["revoked_at"])
        self.assertEqual(self.upload(token=tok["token"])[0], 401)
        self.assertEqual(self.leftovers(), before)
        self.assertEqual(self.req("POST", "/api/receipts/tokens/99999/revoke", {})[0], 404)

    def test_token_compare_is_constant_time(self):
        tok = self.mint()
        with mock.patch.object(apimod.hmac, "compare_digest", wraps=hmac.compare_digest) as cd:
            self.assertEqual(self.upload(token=tok["token"])[0], 201)
        self.assertGreaterEqual(cd.call_count, 1)
        self.assertTrue(all(len(c.args[0]) == 64 for c in cd.call_args_list))

    def test_31st_upload_on_one_token_is_429_and_another_token_still_works(self):
        tok, other = self.mint("a"), self.mint("b")
        for k in range(apimod.RECEIPT_TOKEN_DAY_LIMIT):
            self.assertEqual(self.upload(token=tok["token"])[0], 201, k)
        before = self.leftovers()
        st, res, _ = self.upload(token=tok["token"])
        self.assertEqual(st, 429, res)
        self.assertEqual(self.leftovers(), before)
        self.assertEqual(self.upload(token=other["token"])[0], 201)

    def test_a_token_is_refused_on_every_other_route(self):
        tok = self.mint()
        src = (ROOT / "moneyhub_oss" / "api.py").read_text() + (ROOT / "moneyhub_oss" / "server.py").read_text()
        paths = sorted(set(re.findall(r'"(/api/[a-z/]*[a-z])"', src)) - {"/api/receipts/upload"})
        paths += ["/api/receipts/1", "/api/receipts/1/photo", "/api/receipts/1/delete", f"/api/receipts/tokens/{tok['id']}/revoke",
                  "/api/feedback/1/undo", "/api/transactions/x", "/api/taxonomy/fun", "/api/goals/1"]
        self.assertGreater(len(paths), 40)
        for p in paths:
            for m in ("GET", "POST"):
                st, res, _ = self.req(m, p, {} if m == "POST" else None, headers={"Authorization": f"Bearer {tok['token']}"}, csrf=False)
                self.assertEqual(st, 401, (m, p, res))
        self.assertEqual(self.upload(token=tok["token"])[0], 201)


class ReadAndDelete(ReceiptServer):
    def test_list_detail_photo_and_delete(self):
        st, res, _ = self.upload(session="rd")
        self.upload(PNG, "image/png", session="rd")
        rid = res["id"]
        st, lst, _ = self.req("GET", "/api/receipts")
        row = next(i for i in lst["items"] if i["id"] == rid)
        self.assertEqual((row["status"], row["photos"], row["item_count"], row["link_state"], row["total_cents"]), ("received", 2, 0, None, None))
        st, det, h = self.req("GET", f"/api/receipts/{rid}")
        self.assertEqual(st, 200)
        self.assertEqual([f["seq"] for f in det["files"]], [1, 2])
        self.assertFalse(any(f["photo"] for f in det["files"]))
        self.assertNotIn("identity_key", det)
        self.assertEqual((det["items"], det["links"]), ([], []))
        self.assertEqual(h["cache-control"], "no-store")
        self.assertEqual(self.req("GET", f"/api/receipts/{rid}/photo")[0], 404)
        self.assertEqual(self.req("GET", "/api/receipts/999999")[0], 404)
        photos = rstore.photos_dir(self.cfg.data_dir)
        photos.mkdir(mode=0o700, exist_ok=True)
        fake = b"\xff\xd8\xff\xdbSTRIPPED" + bytes(64)
        sha = hashlib.sha256(fake).hexdigest()
        (photos / f"{sha}.jpg").write_bytes(fake)
        with self.db() as conn:
            conn.execute("UPDATE receipt_files SET sha256=?, stripped_at=? WHERE receipt_id=? AND seq=1", (sha, hubdb.now(), rid))
            conn.execute("INSERT INTO receipt_items(receipt_id, line, description, line_cents, category) VALUES(?,?,?,?,?)", (rid, 1, "MILK", 349, "groceries"))
        st, body, h = self.req("GET", f"/api/receipts/{rid}/photo")
        self.assertEqual((st, body, h["content-type"], h["cache-control"]), (200, fake, "image/jpeg", "no-store"))
        self.assertEqual(self.req("GET", f"/api/receipts/{rid}/photo?seq=2")[0], 404)
        det = self.req("GET", f"/api/receipts/{rid}")[1]
        self.assertEqual(([f["photo"] for f in det["files"]], det["items"][0]["description"]), ([True, False], "MILK"))
        self.assertEqual(next(i for i in self.req("GET", "/api/receipts")[1]["items"] if i["id"] == rid)["item_count"], 1)
        raw_names = [f["inbox_name"] for f in self.db().execute("SELECT inbox_name FROM receipt_files WHERE receipt_id=?", (rid,))]
        st, d, _ = self.req("POST", f"/api/receipts/{rid}/delete", {})
        self.assertEqual((st, d["status"], d["files_removed"]), (200, "deleted", 3))
        self.assertFalse((photos / f"{sha}.jpg").exists())
        self.assertFalse(any((self.inbox / n).exists() for n in raw_names))
        self.assertEqual(self.req("GET", f"/api/receipts/{rid}/photo")[0], 404)
        self.assertNotIn(rid, [i["id"] for i in self.req("GET", "/api/receipts")[1]["items"]])
        self.assertEqual(self.req("GET", f"/api/receipts/{rid}")[1]["status"], "deleted")
        self.assertEqual(self.req("POST", f"/api/receipts/{rid}/delete", {})[0], 200)
        self.assertEqual(self.req("POST", "/api/receipts/999999/delete", {})[0], 404)

    def test_a_linked_receipt_is_not_deleted_and_link_state_shows(self):
        rid = self.upload()[1]["id"]
        with self.db() as conn:
            conn.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, created_at, updated_at) VALUES(?,?,?,?,?)",
                         (rid, "t-pending", "pending_hint", hubdb.now(), hubdb.now()))
            conn.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, created_at, updated_at) VALUES(?,?,?,?,?)",
                         (rid, "t-other", "rejected", hubdb.now(), hubdb.now()))
        self.assertEqual(next(i for i in self.req("GET", "/api/receipts")[1]["items"] if i["id"] == rid)["link_state"], "pending_hint")
        with self.db() as conn:
            conn.execute("UPDATE receipt_links SET state='linked' WHERE transaction_id='t-pending'")
        self.assertEqual(next(i for i in self.req("GET", "/api/receipts")[1]["items"] if i["id"] == rid)["link_state"], "linked")
        self.assertEqual(self.req("POST", f"/api/receipts/{rid}/delete", {})[0], 409)

    def test_service_worker_never_caches_the_api(self):
        sw = (ROOT / "moneyhub_oss" / "static" / "sw.js").read_text()
        self.assertIn('if (url.pathname.startsWith("/api/")) return;', sw)

    def test_receipt_ids_and_sessions_never_reach_the_access_log(self):
        tok = self.mint()
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"MONEYHUB_LOG": "1"}), contextlib.redirect_stderr(buf):
            self.upload(session="sessXYZ")
            self.req("GET", "/api/receipts/987654")
            self.req("GET", "/api/receipts/987654/photo?seq=1")
            self.req("POST", "/api/receipts/987654/delete", {})
            self.req("POST", f"/api/receipts/tokens/{tok['id']}9876/revoke", {})
            self.upload(token=tok["token"])
        log = buf.getvalue()
        for secret in ("987654", "sessXYZ", tok["token"], "seq="):
            self.assertNotIn(secret, log)
        for shape in ("/api/receipts/upload", "/api/receipts/:id", "/api/receipts/:id/photo", "/api/receipts/:id/delete", "/api/receipts/tokens/:id/revoke"):
            self.assertIn(shape, log)

    def test_route_templates(self):
        self.assertEqual(route_template("/api/receipts/12"), "/api/receipts/:id")
        self.assertEqual(route_template("/api/receipts/12/photo"), "/api/receipts/:id/photo")
        self.assertEqual(route_template("/api/receipts/12/delete"), "/api/receipts/:id/delete")
        self.assertEqual(route_template("/api/receipts/tokens/3/revoke"), "/api/receipts/tokens/:id/revoke")
        self.assertEqual(route_template("/api/receipts/upload"), "/api/receipts/upload")
        self.assertEqual(route_template("/api/receipts/tokens"), "/api/receipts/tokens")


class FlagOff(ReceiptServer):
    receipts = False

    def test_every_receipts_route_is_404_and_nothing_is_written(self):
        for m, p in (("POST", "/api/receipts/upload"), ("GET", "/api/receipts"), ("GET", "/api/receipts/1"), ("GET", "/api/receipts/1/photo"),
                     ("POST", "/api/receipts/1/delete"), ("GET", "/api/receipts/tokens"), ("POST", "/api/receipts/tokens"),
                     ("POST", "/api/receipts/tokens/1/revoke")):
            st, res, _ = (self.upload() if p.endswith("upload") else self.req(m, p, {"label": "x"} if m == "POST" else None))
            self.assertEqual(st, 404, (m, p, res))
        self.assertFalse(self.inbox.exists())
        self.assertFalse((self.cfg.data_dir / rstore.MARKER).exists())
        with self.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM device_tokens").fetchone()[0], 0)
        self.assertEqual(self.req("GET", "/api/home")[0], 200)


class WithPin(ReceiptServer):
    no_auth = False

    def test_upload_needs_the_cookie_or_a_token(self):
        type(self).cookie = None
        self.assertEqual(self.upload()[0], 401)
        self.assertEqual(self.req("POST", "/api/receipts/tokens", {"label": "x"})[0], 401)
        st, _, h = self.req("POST", "/api/login", {"pin": self.pin})
        self.assertEqual(st, 200)
        type(self).cookie = h["set-cookie"].split(";")[0]
        try:
            self.assertEqual(self.upload(csrf=False)[0], 403)
            self.assertEqual(self.upload()[0], 201)
            tok = self.mint()
            self.assertEqual(self.req("GET", "/api/home", headers={"Authorization": f"Bearer {tok['token']}"})[0], 401)
            type(self).cookie = None
            self.assertEqual(self.upload(token=tok["token"])[0], 201)
            self.assertEqual(self.req("GET", "/api/receipts", headers={"Authorization": f"Bearer {tok['token']}"})[0], 401)
        finally:
            type(self).cookie = None


def _hub(tmp: Path, data: str = "hub") -> Hub:
    os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
    if not (tmp / "money.sqlite").exists():
        fixture.build(tmp / "money.sqlite", AS_OF)
    cfg = Config(bank_db=tmp / "money.sqlite", data_dir=tmp / data, pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=True)
    return Hub(cfg)


class Migration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def schema(self, path: Path) -> list[tuple]:
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
        finally:
            conn.close()

    def test_6_applies_on_a_v5_store_keeps_its_rows_and_is_idempotent(self):
        probe = _hub(self.root, "probe")
        t = next(x for x in probe.data()["txns"] if x["amount_cents"] < -2000 and not x["pending"] and not x.get("split_of"))
        probe.close()
        amt = -t["amount_cents"]
        tid = t["transaction_id"]
        db = self.root / "hub" / "hub.sqlite"
        with mock.patch.object(hubdb, "MIGRATIONS", hubdb.MIGRATIONS[:5]):
            conn = hubdb.open_hub(db)
        stamp = hubdb.now()
        for part, cat, cents in ((1, "groceries", amt - 1000), (2, "household", 1000)):
            conn.execute("INSERT INTO txn_splits(transaction_id, part, category, amount_cents, created_at) VALUES(?,?,?,?,?)", (tid, part, cat, cents, stamp))
        after = [{"table": "txn_splits", "key": tid, "rows": hubdb.rows(conn, "SELECT * FROM txn_splits WHERE transaction_id=? ORDER BY rowid", (tid,))}]
        self.assertNotIn("source", after[0]["rows"][0])
        fid = conn.execute("INSERT INTO feedback(created_at, target, target_id, action, payload, before, summary) VALUES(?,?,?,?,?,?,?)",
                           (stamp, "txn", tid, "split", json.dumps({"parts": [], "after": after}),
                            json.dumps({"entries": [{"table": "txn_splits", "key": tid, "rows": []}]}), "Split into 2 parts")).lastrowid
        fb = {"id": fid}
        before_rows = hubdb.rows(conn, "SELECT transaction_id, part, category, amount_cents FROM txn_splits ORDER BY part")
        self.assertEqual(rstore.schema_version(conn), 5)
        conn.close()
        with self.assertRaises(rstore.StoreMismatch):
            rstore.open_store(db)
        self.assertEqual(hubdb.migrate_only(db), list(range(1, hubdb.HEAD + 1)))
        conn = sqlite3.connect(db)
        conn.row_factory = sqlite3.Row
        rows = [dict(r) for r in conn.execute("SELECT * FROM txn_splits ORDER BY part")]
        conn.close()
        self.assertEqual([{k: r[k] for k in ("transaction_id", "part", "category", "amount_cents")} for r in rows], before_rows)
        self.assertEqual({(r["source"], r["receipt_id"]) for r in rows}, {("user", None)})
        shape = self.schema(db)
        for table in ("receipts", "receipt_aliases", "receipt_files", "receipt_items", "receipt_links", "item_rules", "store_flags", "device_tokens"):
            self.assertIn(table, [n for _, n, _ in shape])
        self.assertEqual(hubdb.migrate_only(db), list(range(1, hubdb.HEAD + 1)))
        self.assertEqual(self.schema(db), shape)
        hub = _hub(self.root)
        try:
            st, res = hub.handle("POST", f"/api/feedback/{fb['id']}/undo", {}, {})
            self.assertEqual(st, 200, res)
            self.assertEqual(hubdb.rows(hub.hub, "SELECT * FROM txn_splits"), [])
            self.assertTrue(hub.data()["reconcile"]["ok"])
        finally:
            hub.close()

    def test_no_migrate_open_refuses_on_mismatch_and_never_creates(self):
        missing = self.root / "nothing" / "hub.sqlite"
        with self.assertRaises(rstore.StoreMismatch) as e:
            rstore.open_store(missing)
        self.assertIn("not found", str(e.exception))
        self.assertFalse(missing.exists())
        hub = _hub(self.root)
        hub.close()
        db = self.root / "hub" / "hub.sqlite"
        conn = rstore.open_store(db)
        try:
            self.assertEqual(rstore.schema_version(conn), rstore.EXPECTED_VERSION)
            self.assertEqual(rstore.EXPECTED_VERSION, hubdb.HEAD)
        finally:
            conn.close()
        with self.assertRaises(rstore.StoreMismatch) as e:
            rstore.open_store(db, expected=hubdb.HEAD + 1)
        self.assertIn(f"v{hubdb.HEAD}, this worker needs v{hubdb.HEAD + 1}", str(e.exception))
        shape = self.schema(db)
        raw = sqlite3.connect(db)
        raw.execute("DELETE FROM schema_migrations WHERE version=?", (hubdb.HEAD,))
        raw.commit()
        raw.close()
        with self.assertRaises(rstore.StoreMismatch) as e:
            rstore.open_store(db)
        self.assertIn(f"v{hubdb.HEAD - 1}, this worker needs v{hubdb.HEAD}", str(e.exception))
        self.assertIn("moneyhub_oss migrate", str(e.exception))
        self.assertEqual(self.schema(db), shape)


class StoreSide(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = _hub(Path(self.tmp.name))

    def tearDown(self):
        self.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def test_a_taxonomy_merge_repoints_the_receipt_tables_and_reconcile_stays_green(self):
        h = self.hub
        st, node = h.handle("POST", "/api/taxonomy", {}, {"label": "Snacks", "parent_id": "groceries"})
        self.assertEqual(st, 201, node)
        nid = node["id"]
        stamp = hubdb.now()
        h.hub.execute("INSERT INTO receipts(created_at, updated_at, status, source) VALUES(?,?,?,?)", (stamp, stamp, "decoded", "camera"))
        h.hub.execute("INSERT INTO receipt_items(receipt_id, line, description, line_cents, category) VALUES(1,1,'CHIPS',299,?)", (nid,))
        tid = next(t["transaction_id"] for t in h.data()["txns"] if t["pending"])
        h.hub.execute("INSERT INTO receipt_links(receipt_id, transaction_id, state, category, created_at, updated_at) VALUES(1,?,'pending_hint',?,?,?)", (tid, nid, stamp, stamp))
        h.hub.execute("INSERT INTO item_rules(scope, store, key, category, created_at) VALUES('name','','CHIPS',?,?)", (nid, stamp))
        h._bump()
        self.assertTrue(h.data()["reconcile"]["ok"])
        st, res = h.handle("PATCH", f"/api/taxonomy/{nid}", {}, {"merge_into": "groceries"})
        self.assertEqual(st, 200, res)
        for table in ("item_rules", "receipt_items", "receipt_links"):
            self.assertEqual([r[0] for r in h.hub.execute(f"SELECT category FROM {table}")], ["groceries"], table)
        recon = h.data()["reconcile"]
        self.assertTrue(recon["ok"], [c for c in recon["checks"] if not c["ok"]])
        self.assertTrue(next(c for c in recon["checks"] if c["id"] == "archived")["ok"])

    def test_receipt_categories_count_as_references(self):
        h = self.hub
        stamp = hubdb.now()
        h.hub.execute("INSERT INTO item_rules(scope, store, key, category, created_at) VALUES('upc','','000',?,?)", ("no.such.node", stamp))
        h._bump()
        tax = next(c for c in h.data()["reconcile"]["checks"] if c["id"] == "taxonomy")
        self.assertFalse(tax["ok"])
        self.assertIn("1 dangling references", tax["detail"])

    def test_another_connections_commit_shows_on_the_next_read(self):
        h = self.hub
        t = next(x for x in h.data()["txns"] if not x["pending"] and not x.get("split_of") and x["category"] != "fun")
        st, before = h.handle("GET", f"/api/transactions/{t['transaction_id']}", {}, None)
        self.assertEqual(st, 200)
        self.assertNotEqual(before["category"], "fun")
        other = sqlite3.connect(h.cfg.hub_db, isolation_level=None)
        other.execute("INSERT INTO txn_overrides(transaction_id, category, updated_at) VALUES(?,?,?)", (t["transaction_id"], "fun", hubdb.now()))
        other.close()
        st, after = h.handle("GET", f"/api/transactions/{t['transaction_id']}", {}, None)
        self.assertEqual((st, after["category"]), (200, "fun"))


if __name__ == "__main__":
    unittest.main()
