from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture, hubdb
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from tests.test_browser_ux import NOTICE, UNDONE, _available, _launch, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
AS_OF = "2030-06-15"
PHOTO = str(ROOT / "tests" / "data" / "receipt-synthetic.jpg")
NOISE = ("Failed to load resource", "interactive-widget")
OVERFLOW = "document.documentElement.scrollWidth > document.documentElement.clientWidth + 1"
LINE = {
    413: "Too big: 15 MB at most",
    415: "Not a receipt: a photo or PDF",
    429: "Too many today: try tomorrow",
    507: "Server storage nearly full",
    409: "Too many photos for one receipt",
    "network": "No connection: not sent",
    "offline": "Offline: not sent",
    400: "Not saved (error 400)",
    403: "Not saved (error 403)",
}
RETRY = ("network", "offline", 429, 507)
LINKED = "Matched to a bank charge: tap “Not this charge” first"
CONSENT = "Delete this receipt and its photo? This can't be undone."
ACCEPT = "image/jpeg,image/png,image/heic,image/heif,application/pdf,.jpg,.jpeg,.png,.heic,.heif,.pdf"
PICKS = [
    ("photo.jpg", "image/jpeg", b"\xff\xd8\xff\xe0" + b"\0" * 400, "image/jpeg"),
    ("screenshot.png", "image/png", b"\x89PNG\r\n\x1a\n" + b"\0" * 400, "image/png"),
    ("IMG_0001.HEIC", "image/heic", b"\0\0\0\x18ftypheic" + b"\0" * 400, "image/heic"),
    ("IMG_0002.heic", "", b"\0\0\0\x18ftypheic" + b"\0" * 400, "image/heic"),
    ("IMG_0003.heif", "image/heif", b"\0\0\0\x18ftypmif1" + b"\0" * 400, "image/heic"),
    ("e-receipt.pdf", "application/pdf", b"%PDF-1.7\n" + b"\0" * 400, "application/pdf"),
    ("scan.PDF", "", b"%PDF-1.4\n" + b"\0" * 400, "application/pdf"),
]
RECEIPT_ICON = ["M6 3h12v18l-3-2-3 2-3-2-3 2z", "M9 8h6M9 12h6"]


class _Receipts:
    engine = "chromium"
    receipts = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF
        self.money_db = root / "money.sqlite"
        c = fixture.build(self.money_db, date.fromisoformat(AS_OF))
        cfg = Config(bank_db=self.money_db, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=self.receipts, receipts_min_free_mb=1)
        self.srv = make_server(cfg)
        self.hub = self.srv.app.hub
        fixture.seed_hub(self.hub, c["payday_anchor"])
        self.ids = fixture.seed_receipts(self.hub, self.money_db, date.fromisoformat(AS_OF), photo=Path(PHOTO).read_bytes()) if self.receipts else {}
        self.money_bytes = self.money_db.read_bytes()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.hub.close()
        self.assertEqual(self.money_db.read_bytes(), self.money_bytes, "the bank store never changes through the app")
        self.tmp.cleanup()
        os.environ.pop("MONEYHUB_TODAY", None)

    def api(self, method, path, body=None):
        st, out = self.hub.handle(method, path, {}, body)
        self.assertLess(st, 400, out)
        return out

    def page(self, p, scheme="light", fake=False):
        b = _launch(p, self.engine)
        ctx = b.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True, color_scheme=scheme,
                            service_workers="block" if fake else "allow")
        page = ctx.new_page()
        self.errors, self.requests, self.failed = [], [], []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and not any(n in m.text for n in NOISE) else None)
        page.on("request", lambda r: self.requests.append((r.method, r.url, r.headers.get("content-type"), len(r.post_data_buffer or b""))))
        page.on("response", lambda r: self.failed.append((r.status, r.url)) if r.status >= 400 else None)
        return b, ctx, page

    def go(self, page, route, sel=".card, .empty, .txl"):
        page.goto("about:blank"); page.goto(self.base + "/" + route); page.wait_for_selector(sel); page.wait_for_timeout(350)

    def uploads(self):
        return [r for r in self.requests if r[0] == "POST" and "/api/receipts/upload" in r[1]]

    def pick(self, page, label_sel, files):
        with page.expect_file_chooser() as fc:
            page.click(label_sel)
        self.assertTrue(fc.value.is_multiple())
        fc.value.set_files(files)

    def done_photos(self, page, rid, n):
        page.wait_for_function("([id, n]) => { const d = document.querySelector(`[data-upload-done='${id}']`); return d && d.querySelector('b').textContent === String(n); }", arg=[rid, n])

    def close_sheet(self, page):
        page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")

    def no_overflow(self, page, where):
        self.assertFalse(page.evaluate(OVERFLOW), f"{where} overflows")


class _FlagOff(_Receipts):
    receipts = False
    SCREENS = ["#/dashboard", "#/receipts", "#/receipt?id=1", "#/transactions", "#/spending", "#/recurring", "#/more", "#/checks"]

    def test_no_receipts_ui_no_request_no_error(self):
        for scheme in ("light", "dark"):
            with sync_playwright() as p:
                b, ctx, page = self.page(p, scheme)
                for route in self.SCREENS:
                    self.go(page, route)
                    with self.subTest(scheme=scheme, route=route):
                        found = page.evaluate("""() => ['#receipt-file', '[data-radd]', '.band-cam', '[data-k=receipts]', '[href*="receipt"]', '[data-href*="receipt"]', '.rmatch', '.ritem', '.rlines']
                            .filter((s) => document.querySelector(s))""")
                        self.assertEqual(found, [])
                        self.assertNotIn("receipt", page.inner_text("body").lower())
                        self.assertNotIn("receipt", page.inner_text(".tabs").lower())
                        if route.startswith("#/receipt"):
                            self.assertIn("safe to spend", page.inner_text("[data-card=safe]").lower())
                ctx.close(); b.close()
            self.assertEqual([r for r in self.requests if "/api/receipts" in r[1]], [], scheme)
            self.assertEqual(self.failed, [], scheme)
            self.assertEqual(self.errors, [], scheme)


def answer(status: int, body: dict | None = None):
    return lambda route: route.fulfill(status=status, content_type="application/json", body=json.dumps(body or {"error": "x"}))


class _Upload(_Receipts):
    def test_upload_through_the_camera_input_a_second_photo_joins_and_a_two_photo_pick_is_one_receipt(self):
        n0 = self.api("GET", "/api/receipts")["count"]
        size = Path(PHOTO).stat().st_size
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/dashboard", ".band-cam")
            self.assertEqual(page.get_attribute("#receipt-file", "accept"), ACCEPT)
            self.assertIsNone(page.get_attribute("#receipt-file", "capture"))
            self.assertEqual(page.get_attribute(".band-cam", "aria-label"), "Add receipt")
            self.pick(page, ".band-cam", [PHOTO])
            page.wait_for_selector("[data-upload-done]")
            rid = int(page.get_attribute("[data-upload-done]", "data-upload-done"))
            self.assertEqual(page.inner_text(".sheet .sheet-head .title"), f"Receipt #{rid}")
            self.done_photos(page, rid, 1)
            self.assertIn("saved", page.inner_text("[data-upload-done]"))
            self.assertIn("not set up yet", page.inner_text("[data-upload-note]"))
            (m, url, ctype, n), = self.uploads()
            self.assertEqual(ctype, "image/jpeg")
            row = self.api("GET", f"/api/receipts/{rid}")
            self.assertEqual([(f["mime"], f["bytes"]) for f in row["files"]], [("image/jpeg", size)])
            session = re.search(r"session=([A-Za-z0-9_-]+)", url).group(1)
            self.pick(page, ".sheet label[data-radd='1']", [PHOTO])
            self.done_photos(page, rid, 2)
            self.assertEqual(re.search(r"session=([A-Za-z0-9_-]+)", self.uploads()[1][1]).group(1), session)
            lst = self.api("GET", "/api/receipts")
            self.assertEqual(lst["count"], n0 + 1)
            self.assertEqual(next(r for r in lst["items"] if r["id"] == rid)["photos"], 2)
            page.click(".sheet a.btn.primary"); page.wait_for_selector(f".rhead[data-receipt='{rid}']"); page.wait_for_timeout(300)
            self.assertEqual(page.get_attribute(".rhead", "data-state"), "received")
            self.assertEqual(page.inner_text(".rhead .hero").strip(), "2")
            self.assertEqual(len(page.query_selector_all("[data-photo-wait]")), 2)
            self.assertIsNone(page.query_selector(".rphoto img"))
            self.assertEqual(page.inner_text("[data-photo-wait]").strip(), "not read yet")
            self.go(page, "#/receipts", "#receipt-list")
            self.assertEqual(page.get_attribute("#receipt-list .row", "data-receipt"), str(rid))
            self.assertEqual(page.inner_text("#receipt-list .row .eb").strip().lower(), "saved, not read")
            self.pick(page, ".radd .radd-btn", [PHOTO])
            self.done_photos(page, rid, 3)
            self.pick(page, ".sheet label[data-radd='fresh']", [PHOTO, PHOTO])
            page.wait_for_function("(id) => { const d = document.querySelector('[data-upload-done]'); return d && d.dataset.uploadDone !== String(id) && d.querySelector('b').textContent === '2'; }", arg=rid)
            rid3 = int(page.get_attribute("[data-upload-done]", "data-upload-done"))
            self.assertNotEqual(rid3, rid)
            self.assertEqual(self.api("GET", "/api/receipts")["count"], n0 + 2)
            self.assertEqual(len({re.search(r"session=([A-Za-z0-9_-]+)", u[1]).group(1) for u in self.uploads()}), 2)
            self.close_sheet(page)
            page.wait_for_function("(n) => document.querySelectorAll('#receipt-list .row').length === n", arg=n0 + 2)
            page.evaluate("() => { const s = JSON.parse(localStorage.getItem('mh-receipt-session')); s.at -= 200000; localStorage.setItem('mh-receipt-session', JSON.stringify(s)); }")
            self.go(page, "#/receipts", "#receipt-list")
            self.pick(page, ".radd .radd-btn", [PHOTO])
            page.wait_for_selector("[data-upload-done]")
            self.assertNotEqual(int(page.get_attribute("[data-upload-done]", "data-upload-done")), rid3)
            self.no_overflow(page, "upload sheet")
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_dashboard_receipt_button_keeps_the_next_press_during_upload_refresh(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p, fake=True)
            self.go(page, "#/dashboard", ".band-cam")
            # Let any Home refresh from the first upload land during the next press.
            held = []
            page.route("**/api/home*", lambda route: held.append(route), times=1)
            self.pick(page, ".band-cam", [PHOTO])
            page.wait_for_selector("[data-upload-done]")
            rid = int(page.get_attribute("[data-upload-done]", "data-upload-done"))
            self.close_sheet(page)
            page.locator(".band-cam").hover()
            page.mouse.down()
            if held:
                with page.expect_response("**/api/home*") as home:
                    held[0].continue_()
                home.value.finished()
                page.wait_for_load_state("networkidle")
            with page.expect_file_chooser() as fc:
                page.mouse.up()
            self.assertEqual(fc.value.element.get_attribute("id"), "receipt-file")
            fc.value.set_files([PHOTO])
            self.done_photos(page, rid, 2)
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_photo_library_and_files_every_accepted_kind_goes_through_the_real_input(self):
        n0 = self.api("GET", "/api/receipts")["count"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/dashboard", ".band-cam")
            self.assertEqual(page.eval_on_selector_all(".band-cam svg path", "ps => ps.map((x) => x.getAttribute('d'))"), RECEIPT_ICON)
            self.assertEqual(page.get_attribute(".band-cam", "aria-label"), "Add receipt")
            box = page.query_selector(".band-cam").bounding_box()
            self.assertGreaterEqual(min(box["width"], box["height"]), 44)
            page.evaluate("() => document.addEventListener('change', (e) => { window.__picked = [...e.target.files].map((f) => f.type); }, true)")
            rid = None
            for name, mime, data, sent in PICKS:
                with self.subTest(name=name):
                    k = len(self.uploads())
                    if mime:
                        self.pick(page, ".band-cam" if rid is None else ".sheet label[data-radd='fresh']", [{"name": name, "mimeType": mime, "buffer": data}])
                    else:
                        if rid is not None:
                            page.click(".sheet label[data-radd='fresh']")
                        page.evaluate("""([name, bytes]) => { const dt = new DataTransfer(); dt.items.add(new File([new Uint8Array(bytes)], name, {type: ''}));
                            const inp = document.querySelector('#receipt-file'); inp.files = dt.files; inp.dispatchEvent(new Event('change', {bubbles: true})); }""", [name, list(data)])
                    page.wait_for_function("(id) => { const d = document.querySelector('[data-upload-done]'); return d && d.dataset.uploadDone !== String(id); }", arg=rid)
                    rid = int(page.get_attribute("[data-upload-done]", "data-upload-done"))
                    self.assertEqual(page.evaluate("window.__picked"), [mime])
                    (_, url, ctype, _), = self.uploads()[k:]
                    self.assertEqual(ctype, sent)
                    self.assertEqual([(f["mime"], f["bytes"]) for f in self.api("GET", f"/api/receipts/{rid}")["files"]][-1], (sent, len(data)))
            self.assertEqual(self.api("GET", "/api/receipts")["count"], n0 + len(PICKS))
            self.close_sheet(page)
            self.pick(page, ".band-cam", [{"name": "notes.txt", "mimeType": "text/plain", "buffer": b"total 12.34"}])
            page.wait_for_selector("[data-upload-error]")
            self.assertEqual(page.inner_text("[data-upload-error]").strip(), LINE[415])
            self.assertEqual(page.inner_text(".sheet .btn-row label.radd-btn").strip(), "Try another")
            self.assertEqual(self.api("GET", "/api/receipts")["count"], n0 + len(PICKS))
            self.no_overflow(page, "error sheet")
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_every_error_has_its_line_and_nothing_fails_silently(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p, fake=True)
            self.go(page, "#/dashboard", ".band-cam")
            for code in (413, 415, 429, 507, 409, 400, 403, "network", "offline"):
                with self.subTest(code=code):
                    if code == "offline":
                        ctx.set_offline(True)
                    elif code == "network":
                        page.route("**/api/receipts/upload*", lambda route: route.abort("internetdisconnected"))
                    else:
                        page.route("**/api/receipts/upload*", answer(code))
                    page.set_input_files("#receipt-file", PHOTO)
                    page.wait_for_selector("[data-upload-error]")
                    self.assertEqual(page.inner_text("[data-upload-error]").strip(), LINE[code])
                    self.assertFalse(page.evaluate("document.querySelector('#toast').classList.contains('show')"), "the line shows once, in the sheet")
                    self.assertEqual(page.inner_text(".sheet .sheet-head .title"), "Not sent")
                    if code == 409:
                        self.assertTrue(page.query_selector(".sheet [data-act=r-retry][data-fresh='1']"))
                    retry = page.query_selector(".sheet [data-act=r-retry]:not([data-fresh])")
                    self.assertEqual(bool(retry), code in RETRY, f"Try again on {code}")
                    self.assertLessEqual(len(LINE[code].split()), 7, "one short line")
                    if code == "offline":
                        ctx.set_offline(False)
                    page.unroute("**/api/receipts/upload*")
                    if code == "network":
                        page.click(".sheet [data-act=r-retry]"); page.wait_for_selector("[data-upload-done]")
                    self.close_sheet(page)
            self.assertFalse(page.is_disabled("#receipt-file"))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_a_photo_over_the_cap_is_refused_before_sending_and_one_at_the_cap_goes_through(self):
        from moneyhub_oss.receipts.upload import MAX_BYTES
        head = Path(PHOTO).read_bytes()
        big, cap = Path(self.tmp.name) / "big.jpg", Path(self.tmp.name) / "cap.jpg"
        big.write_bytes(head + b"\0" * (MAX_BYTES + 1 - len(head)))
        cap.write_bytes(head + b"\0" * (MAX_BYTES - len(head)))
        n0 = self.api("GET", "/api/receipts")["count"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/dashboard", ".band-cam")
            page.set_input_files("#receipt-file", str(big))
            page.wait_for_selector("[data-upload-error]")
            self.assertEqual(page.get_attribute("[data-upload-error]", "data-upload-error"), "413")
            self.assertEqual(page.inner_text("[data-upload-error]").strip(), LINE[413])
            self.assertEqual(self.uploads(), [], "nothing is sent")
            self.assertIsNone(page.query_selector(".sheet [data-act=r-retry]"), "no retry that can never work")
            self.assertEqual(self.api("GET", "/api/receipts")["count"], n0)
            self.close_sheet(page)
            page.set_input_files("#receipt-file", str(cap))
            page.wait_for_selector("[data-upload-done]", timeout=60000)
            rid = int(page.get_attribute("[data-upload-done]", "data-upload-done"))
            self.assertEqual(len(self.uploads()), 1)
            self.assertEqual([f["bytes"] for f in self.api("GET", f"/api/receipts/{rid}")["files"]], [MAX_BYTES])
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_progress_is_an_element_and_the_button_never_double_submits(self):
        held = []
        with sync_playwright() as p:
            b, ctx, page = self.page(p, fake=True)
            self.go(page, "#/dashboard", ".band-cam")
            choosers = []
            page.on("filechooser", lambda fc: choosers.append(fc))
            page.route("**/api/receipts/upload*", lambda route: held.append(route))
            page.set_input_files("#receipt-file", [PHOTO, PHOTO])
            page.wait_for_selector(".sheet .rprog")
            self.assertEqual(page.evaluate("[...document.querySelectorAll('.sheet .meter-ends b')].map((x) => x.textContent)"), ["1", "2"])
            self.assertEqual(page.get_attribute(".sheet .rprog", "role"), "img")
            page.wait_for_function("() => document.querySelector('#receipt-file').disabled")
            self.assertEqual(page.get_attribute(".band-cam", "aria-disabled"), "true")
            page.evaluate("document.querySelector('.band-cam').click()")
            page.wait_for_timeout(300)
            self.assertEqual((len(held), len(choosers), len(self.uploads())), (1, 0, 1))
            held[0].fulfill(status=201, content_type="application/json", body=json.dumps({"id": 99, "status": "received", "photos": 1}))
            page.wait_for_function("() => [...document.querySelectorAll('.sheet .meter-ends b')].map((x) => x.textContent).join() === '2,2'")
            for _ in range(50):
                if len(held) > 1:
                    break
                page.wait_for_timeout(100)
            held[1].fulfill(status=201, content_type="application/json", body=json.dumps({"id": 99, "status": "received", "photos": 2}))
            page.wait_for_selector("[data-upload-done='99']")
            self.assertFalse(page.is_disabled("#receipt-file"))
            self.assertIsNone(page.get_attribute(".band-cam", "aria-disabled"))
            self.assertEqual(len(self.uploads()), 2)
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])


class _Detail(_Receipts):
    def test_detail_renders_items_categories_match_split_photo_light_and_dark(self):
        for scheme in ("light", "dark"):
            with sync_playwright() as p:
                b, ctx, page = self.page(p, scheme, fake=True)
                r = self.api("GET", f"/api/receipts/{self.ids['matched']}")
                self.go(page, f"#/receipt?id={self.ids['matched']}", ".rhead")
                self.assertEqual(page.get_attribute(".rhead", "data-state"), "linked")
                self.assertEqual(page.inner_text(".band-eyebrow").strip(), "✓ matched")
                self.assertEqual(page.inner_text(".rhead .hero").strip(), "$29.17")
                rows = [x.inner_text().replace("\n", " | ") for x in page.query_selector_all(".ritems .ritem")]
                self.assertEqual(len(rows), 4)
                for want in ("GROCERIES | BANANAS | built-in | $1.24", "GROCERIES | GV MILK 1GAL | your rule | $3.48",
                             "HOUSEHOLD | BOUNTY TOWELS 6PK | built-in | $13.88", "HARDWARE & PARTS | HDMI CABLE 6FT | your edit | $10.57"):
                    self.assertTrue(any(x.startswith(want) for x in rows), (want, rows))
                legend = page.evaluate("[...document.querySelectorAll('.rsplit .legend [data-cents]')].map((x) => +x.dataset.cents)")
                self.assertEqual(sorted(legend), sorted(abs(p["amount_cents"]) for p in r["charge"]["parts"]))
                self.assertEqual(sum(legend), r["total_cents"])
                colours = page.evaluate("[...document.querySelectorAll('.rsplit .split i')].map((x) => x.style.background)")
                self.assertEqual(len(set(colours)), len(colours), "two parts never share a colour")
                self.assertEqual(page.get_attribute(".rsplit [data-charge]", "data-charge"), "rcpt_demo_walmart")
                page.wait_for_function("() => [...document.querySelectorAll('.rphoto img')].every((i) => i.complete && i.naturalWidth > 0)")
                self.assertEqual(len(page.query_selector_all(".rphoto img")), 2)
                self.no_overflow(page, f"matched {scheme}")
                page.click(".rsplit [data-charge]"); page.wait_for_url("**txn=rcpt_demo_walmart**"); page.wait_for_selector(".sheet.txn-detail")
                self.close_sheet(page)
                self.go(page, f"#/receipt?id={self.ids['asked']}", ".rmatch")
                self.assertEqual(page.inner_text(".rmatch .qtitle"), "Which charge?")
                cands = [x.inner_text() for x in page.query_selector_all(".rmatch .rcands .row[data-action=link]")]
                self.assertEqual(len(cands), 2)
                self.assertTrue(all("Target" in x and "$12.28" in x for x in cands), cands)
                self.assertEqual([x.inner_text() for x in page.query_selector_all(".rmatch .qbtns .btn")], ["None of these"])
                self.go(page, f"#/receipt?id={self.ids['pending']}", ".rmatch")
                self.assertEqual(page.get_attribute(".rmatch", "data-match"), f"pending:{self.ids['pending']}")
                self.assertEqual(page.inner_text(".rmatch .qtitle"), "Waiting to post")
                self.assertIn("PENDING", page.inner_text(".rmatch .rcands .eb"))
                self.go(page, f"#/receipt?id={self.ids['amount']}", ".rmatch")
                self.assertEqual(page.inner_text(".rmatch .qtitle"), "Posted at another amount")
                self.assertTrue(page.query_selector(".rmatch [data-act=r-later]"))
                self.go(page, f"#/receipt?id={self.ids['twin_lost']}", ".rmatch")
                self.assertEqual(page.inner_text(".rmatch .qtitle"), "Charge left the bank")
                self.assertEqual(page.inner_text(".rmatch .qbtns").strip(), "Stop looking")
                self.assertNotIn("pending", page.inner_text(".rmatch").lower())
                self.go(page, f"#/receipt?id={self.ids['needs_look']}", ".rhead")
                self.assertEqual(page.inner_text(".band-eyebrow").strip(), "needs a look")
                self.assertIsNone(page.query_selector(".ritem[data-sheet]"))
                self.go(page, f"#/receipt?id={self.ids['reading']}", ".rhead")
                self.assertEqual(page.get_attribute(".rhead", "data-state"), "received")
                self.assertIsNone(page.query_selector(".rphoto img"))
                self.assertEqual(page.inner_text("[data-photo-wait]").strip(), "not read yet")
                page.route("**/api/receipts/*/photo*", lambda route: route.fulfill(status=404, content_type="application/json", body='{"error":"no photo yet"}'))
                self.go(page, f"#/receipt?id={self.ids['waiting']}", ".rhead")
                page.wait_for_selector("[data-photo-wait]")
                self.assertIsNone(page.query_selector(".rphoto img"))
                page.unroute("**/api/receipts/*/photo*")
                self.go(page, f"#/receipt?id={self.ids['duplicate']}", ".rhead")
                self.assertEqual(page.get_attribute(".action", "data-href"), f"#/receipt?id={self.ids['matched']}")
                self.go(page, "#/receipts", "#receipt-list")
                words = [x.inner_text().strip().lower() for x in page.query_selector_all("#receipt-list .eb")]
                for w in ("✓ matched", "asked", "waiting for the bank", "needs a look", "saved, not read", "duplicate", "no match"):
                    self.assertIn(w, words)
                self.no_overflow(page, f"list {scheme}")
                ctx.close(); b.close()
            self.assertEqual(self.errors, [], scheme)

    def test_empty_list_is_one_line_and_the_add_button(self):
        for rid in self.ids.values():
            self.hub.hub.execute("UPDATE receipts SET status='deleted' WHERE id=?", (rid,))
        self.hub._bump()
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/receipts", "[data-empty=receipts]")
            self.assertEqual(page.inner_text("[data-empty=receipts]").split("\n")[0].strip(), "No receipts yet")
            self.assertEqual(page.inner_text("#view").replace("\n", " ").split("Receipts", 1)[1].split(), ["No", "receipts", "yet", "Add", "receipt"])
            self.assertTrue(page.query_selector("[data-empty=receipts] label.radd-btn[for=receipt-file]"))
            self.assertIsNone(page.query_selector(".kpis, #receipt-list"))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_teach_a_line_then_undo(self):
        rid = self.ids["waiting"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, f"#/receipt?id={rid}", ".ritems")
            page.click(f".ritem[data-id='{rid}:1']"); page.wait_for_selector(".sheet .rscope")
            self.assertEqual(page.get_attribute(".sheet .rscope button.on", "data-scope"), "everywhere")
            page.click(".sheet .rscope [data-scope=this]")
            page.click(".sheet [data-act=i-pick]"); page.wait_for_selector(".sheet [data-picker]")
            page.click(".sheet [data-picker] button[data-cat=household]")
            page.wait_for_selector(f"{NOTICE} .toast-undo")
            item = self.api("GET", f"/api/receipts/{rid}")["items"][0]
            self.assertEqual((item["category"], item["cat_source"]), ("household", "line"))
            page.wait_for_function("(id) => { const r = document.querySelector(`.ritem[data-id='${id}:1']`); return r && r.querySelector('.eb').textContent === 'Household' && r.querySelector('.s').textContent === 'your edit'; }", arg=rid)
            page.click(f"{NOTICE} .toast-undo")
            page.wait_for_function(UNDONE, arg=NOTICE)
            item = self.api("GET", f"/api/receipts/{rid}")["items"][0]
            self.assertEqual((item["category"], item["cat_source"]), ("shopping", "store_default"))
            page.wait_for_function("(id) => document.querySelector(`.ritem[data-id='${id}:1'] .eb`).textContent === 'Shopping'", arg=rid)
            page.click(f".ritem[data-id='{rid}:3']", button="right"); page.wait_for_selector(".sheet .rscope")
            page.click(".sheet [data-act=i-yes]"); page.wait_for_selector(f"{NOTICE} .toast-undo")
            self.assertEqual(self.api("GET", f"/api/receipts/{rid}")["items"][2]["confidence"], "rule")
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_answer_a_match_card_then_undo_and_keep_waiting(self):
        rid = self.ids["asked"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, f"#/receipt?id={rid}", ".rmatch")
            page.click(".rmatch .rcands [data-action=link] >> nth=0")
            page.wait_for_selector(f"{NOTICE} .toast-undo")
            self.assertEqual(self.api("GET", f"/api/receipts/{rid}")["status"], "linked")
            page.wait_for_selector(".rsplit"); self.assertIsNone(page.query_selector(".rmatch"))
            page.click(f"{NOTICE} .toast-undo")
            page.wait_for_function(UNDONE, arg=NOTICE)
            self.assertEqual(self.api("GET", f"/api/receipts/{rid}")["status"], "asked")
            page.wait_for_selector(".rmatch")
            pid = self.ids["pending"]
            self.go(page, f"#/receipt?id={pid}", ".rmatch")
            page.click(".rmatch [data-action=unlink]"); page.wait_for_selector(f"{NOTICE} .toast-undo")
            self.assertEqual(self.api("GET", f"/api/receipts/{pid}")["status"], "decoded")
            page.click(f"{NOTICE} .toast-undo"); page.wait_for_function(UNDONE, arg=NOTICE)
            self.assertEqual(self.api("GET", f"/api/receipts/{pid}")["status"], "pending_hint")
            self.go(page, f"#/receipt?id={self.ids['amount']}", ".rmatch")
            self.assertIsNone(page.query_selector(".rmatch .rwait"))
            page.click(".rmatch [data-act=r-later]")
            page.wait_for_selector(".rmatch .rwait")
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_a_refused_answer_says_why_and_never_saved(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p, fake=True)
            self.go(page, f"#/receipt?id={self.ids['asked']}", ".rmatch")
            page.route("**/api/feedback", answer(409, {"error": "that charge already has a receipt"}))
            page.click(".rmatch .rcands [data-action=link] >> nth=0")
            page.wait_for_function("(n) => [...document.querySelectorAll(n)].some((e) => e.textContent === 'that charge already has a receipt')", arg=NOTICE)
            self.assertIsNone(page.query_selector(f"{NOTICE} .toast-undo"))
            self.assertEqual(self.api("GET", f"/api/receipts/{self.ids['asked']}")["status"], "asked")
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_a_refused_file_says_it_cant_be_read_never_reading(self):
        rid = self.ids["reading"]
        stamp = hubdb.now()
        cur = self.hub.hub.execute("UPDATE receipts SET status='needs_look', checks=?, decoded_at=?, updated_at=? WHERE id=? AND status='received'",
                                   (json.dumps({"reason": "file refused: 7 pages > 6"}), stamp, stamp, rid))
        self.assertEqual(cur.rowcount, 1)
        self.hub.hub.commit(); self.hub._bump()
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, f"#/receipt?id={rid}", ".rhead")
            self.assertEqual(page.inner_text(".rhead [data-refused]").strip(), "Can't read this file")
            self.assertIsNone(page.query_selector(".rhead .hero"))
            self.assertIsNone(page.query_selector("[data-photo-wait]"))
            self.assertEqual(page.inner_text("[data-photo-bad]").strip(), "unreadable")
            self.assertIn("7 pages > 6", page.get_attribute(".rhead .info", "data-info"))
            self.assertEqual(page.inner_text(".rdel label[data-radd='fresh']").strip(), "Try another")
            self.assertTrue(page.query_selector(".rdel [data-act=r-delete]"))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_delete_confirms_first_cancel_keeps_it_confirm_removes_it(self):
        rid = self.ids["waiting"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, f"#/receipt?id={rid}", ".rdel")
            dels = lambda: [r for r in self.requests if r[0] == "POST" and r[1].endswith(f"/api/receipts/{rid}/delete")]
            page.click(".rdel [data-act=r-delete]"); page.wait_for_selector(".sheet .rdel-q")
            self.assertEqual(page.inner_text(".sheet .rdel-q").strip(), CONSENT)
            self.assertIsNone(page.query_selector(".sheet [data-delete-refused]"))
            page.click(".sheet .btn-row [data-act=close]"); page.wait_for_selector(".sheet", state="detached")
            self.assertEqual(dels(), [])
            self.assertIn(rid, [r["id"] for r in self.api("GET", "/api/receipts")["items"]])
            page.click(".rdel [data-act=r-delete]"); page.wait_for_selector(".sheet .rdel-q")
            page.click(".sheet [data-act=r-delete-go]")
            page.wait_for_url("**#/receipts"); page.wait_for_selector("#receipt-list")
            self.assertEqual(len(dels()), 1)
            self.assertIsNone(page.query_selector(f"#receipt-list [data-receipt='{rid}']"))
            self.assertNotIn(rid, [r["id"] for r in self.api("GET", "/api/receipts")["items"]])
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_a_linked_receipt_says_why_before_calling_and_the_409_says_it_again(self):
        rid = self.ids["matched"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, f"#/receipt?id={rid}", ".rdel")
            dels = lambda: [r for r in self.requests if r[0] == "POST" and r[1].endswith(f"/api/receipts/{rid}/delete")]
            page.click(".rdel [data-act=r-delete]"); page.wait_for_selector(".sheet [data-delete-refused]")
            self.assertEqual(page.inner_text(".sheet [data-delete-refused]").strip(), LINKED)
            page.wait_for_timeout(300)
            self.assertEqual(dels(), [])
            page.click(".sheet [data-act=r-delete-go]")
            page.wait_for_function("([n, t]) => [...document.querySelectorAll(n)].some((e) => e.textContent === t)", arg=[NOTICE, LINKED])
            self.assertEqual(len(dels()), 1)
            self.assertIn((409, self.base + f"/api/receipts/{rid}/delete"), self.failed)
            self.assertEqual([x.inner_text().strip() for x in page.query_selector_all(".sheet [data-delete-refused]")], [LINKED])
            self.assertEqual(self.api("GET", f"/api/receipts/{rid}")["status"], "linked")
            self.assertTrue(page.query_selector(".sheet .rdel-q"))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_check_these_uses_the_receipt_line_rows_and_match_card(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.go(page, "#/checks", ".qcard")
            seen = set()
            for _ in range(40):
                key = page.get_attribute(".qcard", "data-check") or page.get_attribute(".qcard", "data-match")
                if key.startswith("receipt:") and "receipt" not in seen:
                    seen.add("receipt")
                    self.assertTrue(page.query_selector(".qcard.rlines .ritem[data-sheet=item]"))
                    page.click(".qcard .ritem[data-sheet=item] >> nth=0"); page.wait_for_selector(".sheet .rscope")
                    self.close_sheet(page)
                elif key.startswith("match:") and "match" not in seen:
                    seen.add("match")
                    self.assertTrue(page.query_selector(".qcard.rmatch [data-act=r-answer]"))
                    self.assertIn(f"#/receipt?id={key.split(':')[1]}", page.get_attribute(".qcard a.btn", "href"))
                    if page.query_selector(".qcard .rcands [data-action=link]"):
                        page.click(".qcard .rcands [data-action=link] >> nth=0"); page.wait_for_selector(f"{NOTICE} .toast-undo")
                        self.assertEqual(self.api("GET", f"/api/receipts/{key.split(':')[1]}")["status"], "linked")
                        page.wait_for_function("(k) => { const c = document.querySelector('.qcard'); return !c || (c.dataset.check || c.dataset.match) !== k; }", arg=key)
                        continue
                if seen == {"receipt", "match"}:
                    break
                page.click(".qcard [data-act=q-skip]"); page.wait_for_function("(k) => { const c = document.querySelector('.qcard'); return c && (c.dataset.check || c.dataset.match) !== k; }", arg=key)
            self.assertEqual(seen, {"receipt", "match"})
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])


def _engines(name, *bases):
    out = {}
    for engine in ("chromium", "webkit"):
        cls = type(f"{name}{engine.title()}", (*bases, unittest.TestCase), {"engine": engine})
        out[cls.__name__] = unittest.skipUnless(_available(engine), f"Playwright {engine} not available")(cls)
    return out


globals().update(_engines("ReceiptsFlagOff", _FlagOff))
globals().update(_engines("ReceiptsUpload", _Upload))
globals().update(_engines("ReceiptsDetail", _Detail))


if __name__ == "__main__":
    unittest.main()
