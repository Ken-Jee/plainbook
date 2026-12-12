from __future__ import annotations

import json
import os
import re
import statistics
import subprocess
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture
from moneyhub_oss.config import Config
from moneyhub_oss.server import make_server
from tests.test_browser_ux import AS_OF, NOTICE, UNDONE, _available, _check_timing, _launch
from tests.test_charts import NODE

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover
    sync_playwright = None

ROOT = Path(__file__).resolve().parent.parent
PHOTO = ROOT / "tests" / "data" / "receipt-synthetic.jpg"
TIMINGS: dict[str, dict] = {}


@unittest.skipUnless(NODE, "node >= 18 not on PATH; category search scorer tests (tests/js/catsearch.test.mjs) skipped")
class ScorerInNode(unittest.TestCase):
    def test_node_scorer_tests_pass(self):
        proc = subprocess.run([NODE, "--test", str(ROOT / "tests" / "js" / "catsearch.test.mjs")], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout[-4000:] + proc.stderr[-2000:])
        m = re.search(r"^\S* ?pass (\d+)", proc.stdout, re.M)
        self.assertTrue(m and int(m.group(1)) >= 15, "too few node tests ran:\n" + proc.stdout[-2000:])


class ScorerFile(unittest.TestCase):
    def test_static_file_is_plain_and_served(self):
        js = (ROOT / "moneyhub_oss" / "static" / "catsearch.js").read_text()
        self.assertNotRegex(js, r"https?://")
        self.assertNotIn("innerHTML", js)
        self.assertNotRegex(js, r"\bfetch\(|XMLHttpRequest")
        html = (ROOT / "moneyhub_oss" / "static" / "index.html").read_text()
        self.assertIn('<script src="/catsearch.js?v=__VERSION__" defer></script>', html)
        self.assertLess(html.index("/catsearch.js"), html.index("/app.js"))
        self.assertIn('"/catsearch.js?v=" + VERSION', (ROOT / "moneyhub_oss" / "static" / "sw.js").read_text())


class _Store(unittest.TestCase):
    receipts = True

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        os.environ["MONEYHUB_TODAY"] = AS_OF
        cls.money_db = root / "money.sqlite"
        c = fixture.build(cls.money_db, date.fromisoformat(AS_OF))
        cfg = Config(bank_db=cls.money_db, data_dir=root / "hub", pin=None, no_auth=True, bind="127.0.0.1", port=0, receipts=cls.receipts, receipts_min_free_mb=1)
        cls.srv = make_server(cfg)
        cls.hub = cls.srv.app.hub
        fixture.seed_hub(cls.hub, c["payday_anchor"])
        cls.rids = fixture.seed_receipts(cls.hub, cls.money_db, date.fromisoformat(AS_OF), photo=PHOTO.read_bytes()) if cls.receipts else {}
        cls.money_bytes = cls.money_db.read_bytes()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close(); cls.hub.close()
        assert cls.money_db.read_bytes() == cls.money_bytes, "the bank store never changes through the app"
        cls.tmp.cleanup()
        os.environ.pop("MONEYHUB_TODAY", None)

    def api(self, method, path, body=None, query=None):
        st, out = self.hub.handle(method, path, query or {}, body)
        self.assertLess(st, 400, out)
        return out


class CategoryHintsApi(_Store):
    receipts = False

    def test_shape_and_contents(self):
        h = self.api("GET", "/api/category-hints")
        self.assertEqual(set(h), {"recent", "top", "merchants", "plaid"})
        nodes = {n["id"]: n for n in self.api("GET", "/api/taxonomy")["nodes"]}
        for c in h["recent"] + h["top"] + list(h["merchants"]) + list(h["plaid"]):
            self.assertIn(c, nodes)
            self.assertFalse(nodes[c]["archived"])
        self.assertLessEqual(len(h["top"]), 8)
        self.assertTrue(all(len(v) <= 8 and all(isinstance(x, str) for x in v) for v in h["merchants"].values()))
        self.assertIn("transportation gas", h["plaid"]["transport.gas"])
        blob = json.dumps(h)
        self.assertNotRegex(blob, r"\$|\d{3,}\.\d\d|cents")

    def test_most_used_counts_the_last_90_days(self):
        items = self.api("GET", "/api/transactions", query={"limit": "5000"})["items"]
        cut = date.fromordinal(date.fromisoformat(AS_OF).toordinal() - 90).isoformat()
        counts: dict[str, int] = {}
        for t in items:
            if t["date"] >= cut:
                counts[t["category"]] = counts.get(t["category"], 0) + 1
        want = [c for c, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))][:8]
        self.assertEqual(self.api("GET", "/api/category-hints")["top"], want)

    def test_recent_follows_your_last_pick_and_its_undo(self):
        items = self.api("GET", "/api/transactions", query={"limit": "500"})["items"]
        t = next(x for x in items if x["spend"] and not x["pending"] and x["category"] != "fun.games")
        r = self.api("POST", "/api/feedback", {"target": "txn", "id": t["id"], "action": "category", "category": "fun.games", "scope": "this"})
        self.assertEqual(self.api("GET", "/api/category-hints")["recent"][0], "fun.games")
        self.api("POST", f"/api/feedback/{r['id']}/undo", {})
        self.assertNotIn("fun.games", self.api("GET", "/api/category-hints")["recent"][:1])


class _Picker:
    engine = "chromium"

    def page(self, p, scheme="light", vp=(390, 844)):
        b = _launch(p, self.engine)
        ctx = b.new_context(viewport={"width": vp[0], "height": vp[1]}, device_scale_factor=2, is_mobile=self.engine != "firefox",
                            has_touch=True, color_scheme=scheme)
        page = ctx.new_page()
        self.errors = []
        noise = ("Failed to load resource", "interactive-widget", "due to access control checks")
        page.on("pageerror", lambda e: self.errors.append(str(e)) if not any(n in str(e) for n in noise) else None)
        page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" and not any(n in m.text for n in noise) else None)
        return b, ctx, page

    def go(self, page, hash_, sel):
        page.goto(self.base + "/" + hash_); page.wait_for_selector(sel); page.wait_for_timeout(250)

    def txn(self, pred=lambda t: True):
        items = self.api("GET", "/api/transactions", query={"limit": "500"})["items"]
        return next(x for x in items if x["spend"] and not x["pending"] and x["category"] not in ("rent",) and pred(x))

    def open_txn_pick(self, page, t=None):
        t = t or self.txn()
        self.go(page, "#/transactions?merchant=" + t["merchant_key"].replace(" ", "%20"), f".row[data-id='{t['id']}']")
        page.click(f".row[data-id='{t['id']}']"); page.wait_for_selector(".sheet [data-act=t-pick]")
        page.click(".sheet [data-act=t-pick]"); page.wait_for_selector(".sheet .cs-q")
        return t

    def focused(self, page, root):
        return page.evaluate("(r) => { const a = document.activeElement; return !!a && a.matches('.cs-q') && !!a.closest(r); }", root)

    def rows(self, page, root):
        return page.eval_on_selector_all(f"{root} .cs-list .cs-row[data-cat]", "els => els.map((e) => e.dataset.cat)")

    def check_search(self, page, root, where):
        self.assertTrue(self.focused(page, root), f"{where}: the search box has focus")
        self.assertGreater(len(self.rows(page, root)), 5, where)
        page.fill(f"{root} .cs-q", "grocr")
        page.wait_for_function("(r) => { const b = document.querySelector(r + ' .cs-list .cs-row[data-cat]'); return b && b.dataset.cat === 'groceries'; }", arg=root)
        page.fill(f"{root} .cs-q", "gr")
        self.assertIn("<mark>Gr</mark>", page.inner_html(f"{root} .cs-list .cs-row[data-cat=groceries] .cs-t"), where)

    def test_every_place_that_picks_a_category_opens_the_search(self):
        t = self.txn(lambda x: -x["amount_cents"] >= 2000)
        rid = self.rids["waiting"]
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            seen = []
            self.open_txn_pick(page, t); self.check_search(page, ".sheet", "transaction"); seen.append("transaction")
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet.txn-detail")
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            page.click(f".row[data-id='{t['id']}']"); page.click(".sheet [data-act=t-split]"); page.click(".sheet [data-split-choice=equal]"); page.wait_for_selector("#split-form")
            page.click(".split-part:nth-child(2) [data-cat-field]"); page.wait_for_selector("#layer-root .cs-q")
            self.check_search(page, "#layer-root", "split part"); seen.append("split")
            page.click("#layer-root .cs-list .cs-row[data-cat=groceries]"); page.wait_for_selector("#layer-root", state="detached")
            self.assertEqual(page.input_value(".split-part:nth-child(2) input[name=cat]"), "groceries")
            self.assertIn("Groceries", page.inner_text(".split-part:nth-child(2) .cs-field"))
            self.assertTrue(page.is_visible("#split-form"), "picking a part's category keeps the split sheet")
            page.click("#split-form button[type=submit]"); page.wait_for_selector(f"{NOTICE} .toast-undo")
            parts = self.hub.hub.execute("SELECT category FROM txn_splits WHERE transaction_id=? ORDER BY part", (t["id"],)).fetchall()
            self.assertEqual([r[0] for r in parts][1:], ["groceries"])
            page.click(f"{NOTICE} .toast-undo"); page.wait_for_function(UNDONE, arg=NOTICE)
            page.keyboard.press("Escape"); page.wait_for_selector(".sheet", state="detached")
            self.go(page, "#/transactions", "[data-pick=category]")
            page.click("[data-pick=category]"); page.wait_for_selector(".sheet .cs-q")
            self.check_search(page, ".sheet", "filter"); seen.append("filter")
            page.keyboard.press("Enter"); page.wait_for_url("**category=groceries**")
            self.go(page, "#/checks", ".qcard")
            if page.query_selector(".qcard [data-act=q-other]") is None:
                for _ in range(10):
                    if page.query_selector(".qcard [data-act=q-other]"):
                        break
                    page.click(".qcard [data-act=q-skip]"); page.wait_for_timeout(250)
            page.click(".qcard [data-act=q-other]"); page.wait_for_selector(".sheet .cs-q")
            self.check_search(page, ".sheet", "check these"); seen.append("checks")
            page.keyboard.press("Escape")
            self.go(page, "#/spending?view=plan", "[data-sheet=category][data-cat='']")
            page.click("[data-sheet=category][data-cat='']"); page.wait_for_selector(".sheet .cs-q")
            self.check_search(page, ".sheet", "plan"); seen.append("plan")
            self.assertNotIn("income.pay", self.rows(page, ".sheet"), "the plan's picker leaves income out")
            page.click(".sheet .cs-list .cs-row[data-cat=groceries]"); page.wait_for_selector("#cat-form input[name=amount]")
            self.assertEqual(page.input_value("#cat-form input[name=category]"), "groceries")
            page.keyboard.press("Escape")
            mk = t["merchant_key"]
            page.goto(self.base + "/#/merchant?key=" + mk.replace(" ", "%20")); page.wait_for_selector("[data-sheet=merchant-edit]", state="attached")
            page.evaluate("document.querySelectorAll('details').forEach((d) => { d.open = true; })")
            page.click("[data-sheet=merchant-edit]"); page.wait_for_selector("#m-form [data-cat-field=category]")
            page.click("#m-form [data-cat-field=category]"); page.wait_for_selector("#layer-root .cs-q")
            self.check_search(page, "#layer-root", "merchant edit"); seen.append("merchant-edit")
            page.keyboard.press("Escape"); page.wait_for_selector("#layer-root", state="detached")
            self.assertTrue(page.is_visible("#m-form"), "Escape closes only the picker")
            page.keyboard.press("Escape")
            page.goto(self.base + "/#/merchant?key=" + mk.replace(" ", "%20")); page.wait_for_selector("[data-teach-open]")
            page.click("[data-teach-open]"); page.wait_for_selector(".sheet [data-act=m-pick]")
            page.click(".sheet [data-act=m-pick]"); page.wait_for_selector(".sheet .cs-q")
            self.check_search(page, ".sheet", "merchant teach"); seen.append("merchant-teach")
            page.keyboard.press("Escape")
            self.go(page, f"#/receipt?id={rid}", ".ritems")
            page.click(f".ritem[data-id='{rid}:1']"); page.wait_for_selector(".sheet [data-act=i-pick]")
            page.click(".sheet [data-act=i-pick]"); page.wait_for_selector(".sheet .cs-q")
            self.check_search(page, ".sheet", "receipt line"); seen.append("receipt")
            page.keyboard.press("Escape")
            self.go(page, "#/categories", ".row.node[data-id='dining.coffee']")
            page.click(".row.node[data-id='dining.coffee']"); page.wait_for_selector("#node-form [data-cat-field=parent_id]")
            page.click("#node-form [data-cat-field=parent_id]"); page.wait_for_selector("#layer-root .cs-q")
            self.assertTrue(self.focused(page, "#layer-root"))
            self.assertNotIn("dining.coffee", self.rows(page, "#layer-root"), "a node cannot go under itself")
            page.fill("#layer-root .cs-q", "shop"); page.wait_for_selector("#layer-root .cs-row[data-cat=shopping]")
            page.click("#layer-root .cs-row[data-cat=shopping]"); page.wait_for_selector("#layer-root", state="detached")
            self.assertEqual(page.input_value("#node-form input[name=parent_id]"), "shopping")
            page.click("#node-form [data-cat-field=parent_id]"); page.click("#layer-root [data-cs-none]")
            self.assertEqual(page.input_value("#node-form input[name=parent_id]"), "")
            page.click("#node-form [data-cat-field=merge_into]"); page.wait_for_selector("#layer-root .cs-q")
            self.check_search(page, "#layer-root", "merge into"); seen.append("tree")
            page.keyboard.press("Escape"); page.keyboard.press("Escape")
            self.assertEqual(next(n for n in self.api("GET", "/api/taxonomy")["nodes"] if n["id"] == "dining.coffee")["parent_id"], "dining")
            ctx.close(); b.close()
        self.assertEqual(len(seen), 9)
        self.assertEqual(self.errors, [])

    def test_type_then_enter_files_it_and_undo(self):
        t = self.txn(lambda x: x["category"] != "groceries")
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.open_txn_pick(page, t)
            page.keyboard.type("grocr")
            page.wait_for_function("() => document.querySelector('.sheet .cs-list .cs-row').dataset.cat === 'groceries'")
            page.keyboard.press("Enter"); page.wait_for_selector(f"{NOTICE} .toast-undo")
            got = self.api("GET", "/api/transactions/" + t["id"])
            self.assertEqual(got["category"], "groceries")
            page.click(f"{NOTICE} .toast-undo"); page.wait_for_function(UNDONE, arg=NOTICE)
            self.assertEqual(self.api("GET", "/api/transactions/" + t["id"])["category"], t["category"])
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_empty_box_shows_recent_and_most_used_then_the_tree(self):
        t = self.txn()
        fb = self.api("POST", "/api/feedback", {"target": "txn", "id": t["id"], "action": "category", "category": "fun.events", "scope": "this"})
        try:
            with sync_playwright() as p:
                b, ctx, page = self.page(p)
                self.open_txn_pick(page, t)
                page.wait_for_selector(".sheet .cs-h:has-text('Recent')")
                heads = page.eval_on_selector_all(".sheet .cs-list .cs-h", "els => els.map((e) => e.textContent)")
                self.assertEqual(heads, ["Recent", "Most used", "All"])
                kids = page.eval_on_selector_all(".sheet .cs-list > *", "els => els.map((e) => e.dataset.cat || '#' + e.textContent)")
                self.assertEqual(kids[1], "fun.events")
                top = self.api("GET", "/api/category-hints")["top"]
                most = kids[kids.index("#Most used") + 1:kids.index("#All")]
                self.assertEqual(most, [c for c in top if c not in kids[1:kids.index("#Most used")]][:len(most)])
                tree = kids[kids.index("#All") + 1:]
                self.assertEqual(len(tree), len([n for n in self.api("GET", "/api/taxonomy")["nodes"] if not n["archived"]]))
                page.fill(".sheet .cs-q", "qqqzzz")
                self.assertIn("No match", page.inner_text(".sheet .cs-list"))
                self.assertTrue(page.query_selector(".sheet [data-cs-create]"))
                page.fill(".sheet .cs-q", "groceries")
                self.assertIsNone(page.query_selector(".sheet [data-cs-create]"), "an exact name offers no Create")
                ctx.close(); b.close()
        finally:
            self.api("POST", f"/api/feedback/{fb['id']}/undo", {})
        self.assertEqual(self.errors, [])

    def test_create_from_the_search_then_file_into_it(self):
        t = self.txn()
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.open_txn_pick(page, t)
            page.fill(".sheet .cs-q", f"Kite gear {self.engine}")
            page.click(".sheet [data-cs-create]")
            page.wait_for_selector(f".sheet .sheet-head .title:has-text('under')")
            self.assertTrue(self.focused(page, ".sheet"))
            opts = self.rows(page, ".sheet")
            self.assertTrue(opts and all(n.count(".") <= 1 for n in opts), opts)
            page.fill(".sheet .cs-q", "fun"); page.click(".sheet .cs-row[data-cat=fun]")
            page.wait_for_selector(f"{NOTICE} .toast-undo")
            nid = f"fun.kite_gear_{self.engine}"
            node = next(n for n in self.api("GET", "/api/taxonomy")["nodes"] if n["id"] == nid)
            self.assertEqual((node["label"], node["parent_id"]), (f"Kite gear {self.engine}", "fun"))
            self.assertEqual(self.api("GET", "/api/transactions/" + t["id"])["category"], nid)
            page.click(f"{NOTICE} .toast-undo"); page.wait_for_function(UNDONE, arg=NOTICE)
            self.api("POST", "/api/taxonomy", {"label": "Weekend kite gear and boards plus one", "parent_id": "fun"})
            page.reload(); self.open_txn_pick(page, t)
            page.fill(".sheet .cs-q", "Weekend kite gear and boards plus two")
            page.click(".sheet [data-cs-create]"); page.wait_for_selector(".sheet .sheet-head .title:has-text('under')")
            page.fill(".sheet .cs-q", "fun"); page.click(".sheet .cs-row[data-cat=fun]")
            page.wait_for_function("(n) => [...document.querySelectorAll(n)].some((e) => e.textContent.includes('already exists'))", arg=NOTICE)
            self.assertEqual(self.api("GET", "/api/transactions/" + t["id"])["category"], t["category"])
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def geometry(self, page):
        return page.evaluate("""() => {
            const s = document.querySelector('.sheet.picker'), box = document.querySelector('.sheet .cs-box'), first = document.querySelector('.sheet .cs-list .cs-row');
            const r = (e) => { if (!e) return null; const b = e.getBoundingClientRect(); return [Math.round(b.top), Math.round(b.bottom), Math.round(b.height)]; };
            return { sheet: r(s), box: r(box), first: r(first), vh: Math.round(visualViewport.height), ow: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
                     rows: [...document.querySelectorAll('.sheet .cs-row')].slice(0, 12).map((e) => Math.round(e.getBoundingClientRect().height)) };
        }""")

    def test_no_layout_jump_and_fits_above_the_keyboard(self):
        with sync_playwright() as p:
            b, ctx, page = self.page(p)
            self.open_txn_pick(page); page.wait_for_function("() => document.querySelector('.sheet.picker').getAnimations().every((a) => a.playState !== 'running')")
            g0 = self.geometry(page)
            for i, ch in enumerate("groceri"):
                page.keyboard.type(ch); page.wait_for_timeout(30)
                g = self.geometry(page)
                self.assertEqual((g["sheet"], g["box"]), (g0["sheet"], g0["box"]), f"keystroke {i + 1} moved the sheet or the box")
                self.assertFalse(g["ow"])
            self.assertTrue(all(h >= 44 for h in g["rows"]), g["rows"])
            page.set_viewport_size({"width": 390, "height": 508}); page.wait_for_timeout(250)
            k0 = self.geometry(page)
            self.assertLessEqual(k0["sheet"][1], 508)
            self.assertGreaterEqual(k0["box"][0], 0)
            self.assertLessEqual(k0["first"][1], 508, "the best match sits above the keyboard")
            page.fill(".sheet .cs-q", "")
            for ch in "doctor":
                page.keyboard.type(ch); page.wait_for_timeout(30)
                g = self.geometry(page)
                self.assertEqual((g["sheet"], g["box"]), (k0["sheet"], k0["box"]))
            ctx.close(); b.close()
        self.assertEqual(self.errors, [])

    def test_keystroke_cost(self):
        queries = ["groceries", "gr fo", "resturant", "doctor", "gas", "coffee", "subscriptions", "zzqx"]
        out = {}
        with sync_playwright() as p:
            for rate in ([1, 4] if self.engine == "chromium" else [1]):
                b, ctx, page = self.page(p)
                if rate > 1:
                    cdp = ctx.new_cdp_session(page); cdp.send("Emulation.setCPUThrottlingRate", {"rate": rate})
                self.open_txn_pick(page); page.wait_for_timeout(300)
                page.evaluate("""() => { window.MH_FRAME = []; const q = document.querySelector('.sheet .cs-q');
                    q.addEventListener('input', () => { const t0 = performance.now(); requestAnimationFrame(() => setTimeout(() => window.MH_FRAME.push(performance.now() - t0), 0)); }); }""")
                page.evaluate("window.MH_CATSEARCH_STATS.length = 0")
                for q in queries:
                    page.fill(".sheet .cs-q", "")
                    for ch in q:
                        page.keyboard.type(ch); page.wait_for_timeout(40)
                page.wait_for_timeout(200)
                render = page.evaluate("window.MH_CATSEARCH_STATS.slice()")
                frame = page.evaluate("window.MH_FRAME.slice()")
                nodes = page.evaluate("MHCatSearch && document.querySelectorAll('.sheet .cs-row').length")
                ctx.close(); b.close()
                q95 = lambda xs: sorted(xs)[int(len(xs) * 0.95)]
                out[f"cpu{rate}x"] = {"keystrokes": len(render), "render_median_ms": round(statistics.median(render), 2), "render_p95_ms": round(q95(render), 2),
                                      "frame_median_ms": round(statistics.median(frame), 2), "frame_p95_ms": round(q95(frame), 2), "rows_last": nodes}
                self.assertGreaterEqual(len(render), sum(len(q) for q in queries))
                _check_timing(self, render, 24 * rate, out, p95=True)
        TIMINGS[self.engine] = {**out, "taxonomy_nodes": len(self.api("GET", "/api/taxonomy")["nodes"])}
        path = os.environ.get("MONEYHUB_TIMINGS_OUT")
        if path:
            Path(path).write_text(json.dumps(TIMINGS, indent=1))
        print(f"\ncategory search timings ({self.engine}): {TIMINGS[self.engine]}")
        self.assertEqual(self.errors, [])


@unittest.skipUnless(_available("chromium"), "Playwright Chromium not available")
class PickerChromium(_Picker, _Store):
    engine = "chromium"


@unittest.skipUnless(_available("webkit"), "Playwright WebKit not available")
class PickerWebKit(_Picker, _Store):
    engine = "webkit"


if __name__ == "__main__":
    unittest.main()
