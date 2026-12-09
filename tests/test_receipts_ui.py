from __future__ import annotations

import os
import re
import tempfile
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config

ROOT = Path(__file__).resolve().parent.parent
AS_OF = date(2030, 6, 15)
PHOTO = (ROOT / "tests" / "data" / "receipt-synthetic.jpg").read_bytes()


class _Demo(unittest.TestCase):
    receipts = True

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        self.money_db = root / "money.sqlite"
        c = fixture.build(self.money_db, AS_OF)
        self.cfg = Config(bank_db=self.money_db, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=self.receipts)
        self.h = Hub(self.cfg)
        fixture.seed_hub(self.h, c["payday_anchor"])
        self.ids = fixture.seed_receipts(self.h, self.money_db, AS_OF, photo=PHOTO) if self.receipts else {}

    def tearDown(self):
        self.h.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        self.tmp.cleanup()

    def get(self, path: str):
        st, out = self.h.handle("GET", path, {}, None)
        self.assertEqual(st, 200, out)
        return out


class FlagOn(_Demo):
    def test_meta_says_receipts_are_on(self):
        self.assertIs(self.get("/api/meta")["receipts"], True)
        self.assertIs(self.get("/api/home")["meta"]["receipts"], True)

    def test_the_demo_has_every_state_and_still_reconciles(self):
        items = {r["id"]: r for r in self.get("/api/receipts")["items"]}
        want = {"matched": "linked", "asked": "asked", "pending": "pending_hint", "waiting": "decoded", "needs_look": "needs_look",
                "amount": "asked", "twin_lost": "asked", "unmatched": "unmatched", "reading": "received", "duplicate": "duplicate"}
        self.assertEqual({k: items[self.ids[k]]["status"] for k in want}, want)
        self.assertEqual(items[self.ids["matched"]]["link_state"], "linked")
        self.assertEqual(items[self.ids["pending"]]["link_state"], "pending_hint")
        self.assertEqual(items[self.ids["matched"]]["photos"], 2)
        self.assertTrue(all(r.get("updated_at") for r in items.values()), "the list carries each receipt's last-photo time")
        rec = self.h.data()["reconcile"]
        self.assertTrue(rec["ok"], [c for c in rec["checks"] if not c["ok"]])

    def test_detail_of_a_linked_receipt_carries_its_charge_and_the_parts_add_up(self):
        r = self.get(f"/api/receipts/{self.ids['matched']}")
        ch = r["charge"]
        self.assertIsNone(r["match"])
        self.assertTrue(ch["found"] and ch["state"] == "linked" and ch["split_by"] == "receipt" and not ch["pending"])
        self.assertEqual(ch["transaction_id"], "rcpt_demo_walmart")
        self.assertEqual(ch["amount_cents"], -r["total_cents"])
        self.assertEqual(sum(abs(p["amount_cents"]) for p in ch["parts"]), r["total_cents"])
        self.assertEqual({p["category"] for p in ch["parts"]}, {"groceries", "household", "tech.hardware"})
        self.assertTrue(all(p["path"] for p in ch["parts"]))
        self.assertTrue(ch["merchant_key"] and ch["account"] and ch["date"])
        self.assertEqual([f["photo"] for f in r["files"]], [True, True])

    def test_detail_of_an_asked_receipt_carries_the_same_card_check_these_asks(self):
        card = next(i for i in self.get("/api/checks")["items"] if i["key"] == f"match:{self.ids['asked']}")
        r = self.get(f"/api/receipts/{self.ids['asked']}")
        self.assertEqual({k: v for k, v in r["match"].items() if k != "later"}, card)
        self.assertIs(r["match"]["later"], False)
        self.assertEqual([o["action"] for o in r["match"]["options"]], ["link", "link", "none"])
        self.assertIsNone(r["charge"])
        st, _ = self.h.handle("POST", f"/api/checks/match:{self.ids['amount']}", {}, {"action": "later"})
        self.assertEqual(st, 200)
        r = self.get(f"/api/receipts/{self.ids['amount']}")
        self.assertEqual((r["match"]["reason"], r["match"]["later"]), ("amount", True))
        self.assertEqual([o["action"] for o in r["match"]["options"]], ["none", "later"])
        tl = self.get(f"/api/receipts/{self.ids['twin_lost']}")["match"]
        self.assertEqual((tl["reason"], [o["label"] for o in tl["options"]]), ("twin_lost", ["Stop looking"]))

    def test_detail_of_a_pending_hint_names_the_pending_charge_and_splits_nothing(self):
        r = self.get(f"/api/receipts/{self.ids['pending']}")
        ch = r["charge"]
        self.assertIsNone(r["match"])
        self.assertTrue(ch["found"] and ch["pending"] and ch["state"] == "pending_hint")
        self.assertEqual((ch["parts"], ch["split_by"]), ([], None))

    def test_the_answers_the_page_sends_work_and_undo(self):
        rid = self.ids["asked"]
        r = self.get(f"/api/receipts/{rid}")
        st, fb = self.h.handle("POST", "/api/feedback", {}, {"target": "receipt", "id": r["match"]["options"][0]["id"], "action": "link"})
        self.assertEqual(st, 201, fb)
        r = self.get(f"/api/receipts/{rid}")
        self.assertEqual((r["status"], r["match"], r["charge"]["state"]), ("linked", None, "linked"))
        st, _ = self.h.handle("POST", f"/api/feedback/{fb['id']}/undo", {}, {})
        self.assertEqual(st, 200)
        self.assertEqual(self.get(f"/api/receipts/{rid}")["status"], "asked")
        line = f"{self.ids['waiting']}:1"
        st, fb = self.h.handle("POST", "/api/feedback", {}, {"target": "item", "id": line, "action": "category", "scope": "this", "category": "household"})
        self.assertEqual(st, 201, fb)
        self.assertEqual(self.get(f"/api/receipts/{self.ids['waiting']}")["items"][0]["category"], "household")
        self.assertEqual(self.h.handle("POST", f"/api/feedback/{fb['id']}/undo", {}, {})[0], 200)
        self.assertEqual(self.get(f"/api/receipts/{self.ids['waiting']}")["items"][0]["category"], "shopping")

    def test_delete_is_refused_while_linked_and_a_deleted_detail_reads_nothing_more(self):
        st, out = self.h.handle("POST", f"/api/receipts/{self.ids['matched']}/delete", {}, {})
        self.assertEqual(st, 409, out)
        st, out = self.h.handle("POST", f"/api/receipts/{self.ids['waiting']}/delete", {}, {})
        self.assertEqual((st, out["status"]), (200, "deleted"))
        r = self.get(f"/api/receipts/{self.ids['waiting']}")
        self.assertEqual((r["status"], r["match"], r["charge"]), ("deleted", None, None))
        self.assertNotIn(self.ids["waiting"], [x["id"] for x in self.get("/api/receipts")["items"]])


class DefaultOn(unittest.TestCase):
    """A fresh install shows Receipts; MONEYHUB_RECEIPTS=0 (or false/no/off) hides it."""

    def meta(self, env):
        before = os.environ.pop("MONEYHUB_RECEIPTS", None)
        try:
            if env is not None:
                os.environ["MONEYHUB_RECEIPTS"] = env
            with tempfile.TemporaryDirectory() as d:
                cfg = Config(bank_db=Path(d) / "money.sqlite", data_dir=Path(d) / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0)
                h = Hub(cfg)
                try:
                    return h.handle("GET", "/api/meta", {}, None)[1]["receipts"], h.handle("GET", "/api/receipts", {}, None)[0]
                finally:
                    h.close()
        finally:
            os.environ.pop("MONEYHUB_RECEIPTS", None)
            if before is not None:
                os.environ["MONEYHUB_RECEIPTS"] = before

    def test_receipts_are_on_unless_the_env_turns_them_off(self):
        for env in (None, "", "1", "yes"):
            self.assertEqual(self.meta(env), (True, 200), env)
        for env in ("0", "false", "OFF", " no "):
            self.assertEqual(self.meta(env), (False, 404), env)


class FlagOff(_Demo):
    receipts = False

    def test_meta_says_off_and_every_receipts_route_stays_a_404(self):
        self.assertIs(self.get("/api/meta")["receipts"], False)
        self.assertIs(self.get("/api/home")["meta"]["receipts"], False)
        for path in ("/api/receipts", "/api/receipts/1", "/api/receipts/1/photo"):
            self.assertEqual(self.h.handle("GET", path, {}, None)[0], 404, path)


class Static(unittest.TestCase):
    def test_the_app_only_shows_receipts_behind_the_flag(self):
        js = (ROOT / "moneyhub_oss" / "static" / "app.js").read_text()
        self.assertIn("...(receiptsOn() ? { receipts: receiptsView, receipt: receiptPage } : {})", js)
        self.assertIn('const cam = receiptsOn() ? rAddBtn(', js)
        self.assertIn('const rl = receiptsOn() ? get("/api/receipts")', js)
        self.assertIn('if (cur && receiptsOn() && (cur.kind === "receipt" || cur.kind === "match"))', js)
        self.assertIn('window.mhSessionFetch("/api/receipts/upload?session=" + encodeURIComponent(session), { method: "POST", body: f, headers: { "Content-Type": rMime(f) }', js)
        self.assertNotIn("FormData(", js.split("const receiptsOn = () =>")[1].split("function openSheet(")[0])
        self.assertIn('accept: R_ACCEPT, multiple: true', js)

    def test_the_add_button_offers_photo_library_and_files_and_accepts_only_what_the_pipeline_reads(self):
        from moneyhub_oss.receipts.upload import TYPES
        js = (ROOT / "moneyhub_oss" / "static" / "app.js").read_text()
        rec = js.split("const receiptsOn = () =>")[1].split("function openSheet(")[0]
        self.assertNotIn("capture", rec.replace("no capture attribute", "").replace("No capture attribute", ""))
        accept = re.search(r'const R_ACCEPT = "([^"]+)";', js).group(1).split(",")
        mimes = {a for a in accept if "/" in a}
        exts = {a[1:] for a in accept if a.startswith(".")}
        sent = {"image/heic" if m == "image/heif" else m for m in mimes}
        self.assertEqual(sent, set(TYPES))
        ext_map = dict(re.findall(r'(\w+): "([a-z]+/[a-z]+)"', re.search(r"const R_EXT = \{([^}]+)\}", js).group(1)))
        self.assertEqual(set(ext_map), exts)
        self.assertLessEqual(set(ext_map.values()), set(TYPES))
        self.assertIn('415: "Not a receipt: a photo or PDF"', js)
        self.assertIn('>${icon("receipt")}${label ?', rec)
        self.assertNotIn('icon("camera")', js)

    def test_the_apps_upload_cap_is_the_servers(self):
        from moneyhub_oss.receipts.upload import MAX_BYTES
        js = (ROOT / "moneyhub_oss" / "static" / "app.js").read_text()
        m = re.search(r"const R_MAX_BYTES = (\d+) \* (\d+) \* (\d+);", js)
        self.assertIsNotNone(m)
        self.assertEqual(int(m.group(1)) * int(m.group(2)) * int(m.group(3)), MAX_BYTES)
        self.assertIn("if (f.size > R_MAX_BYTES) { code = 413; break; }", js)

    def test_the_service_worker_still_never_caches_the_api(self):
        sw = (ROOT / "moneyhub_oss" / "static" / "sw.js").read_text()
        self.assertIn('if (url.pathname.startsWith("/api/")) return;', sw)


if __name__ == "__main__":
    unittest.main()
