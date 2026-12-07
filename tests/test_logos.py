from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import stat
import struct
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

from moneyhub_oss import fixture, logos
from moneyhub_oss.api import Hub
from moneyhub_oss.config import Config
from tests.test_api import AS_OF, ServerCase

ROOT = Path(__file__).resolve().parent.parent


def png(w: int = 64, h: int = 64, pad: int = 0) -> bytes:
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h) + b"\x08\x06\x00\x00\x00" + b"\x00" * (8 + pad)


def jpg(w: int = 64, h: int = 64) -> bytes:
    return b"\xff\xd8\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00" + b"\x00" * 9 + b"\xff\xc0" + struct.pack(">HBHH", 17, 8, h, w) + b"\x00" * 12


USERINFO = "u:p@"


class FakeWeb:

    def __init__(self, pages: dict):
        self.pages, self.asked = pages, []

    def __call__(self, url, limit, domain):
        self.asked.append(url)
        if url not in self.pages:
            raise OSError("no such host")
        final, body, ctype = self.pages[url]
        return final, body[: limit + 1], ctype


def home(title: str, icons: str = "") -> bytes:
    return f"<html><head><title>{title}</title>{icons}</head></html>".encode()


def tx(key, name, role="discretionary", cents=-1200, logo=None, site=None, cat="dining"):
    return {"merchant_key": key, "merchant": name, "role": role, "amount_cents": cents, "category": cat, "logo_url": logo, "website": site}


class Rules(unittest.TestCase):
    def test_candidates_and_title_check(self):
        self.assertEqual(logos.candidates("Fresh Mart"), ["freshmart.com"])
        self.assertEqual(logos.candidates("A1"), [])
        self.assertFalse(logos.names_merchant("freshmart.com is for sale", "FreshMart"))
        self.assertFalse(logos.names_merchant("Comet Gym", "Pizza Comet"))
        self.assertFalse(logos.names_merchant("Welcome to freshmart.com", "FreshMart"))
        self.assertTrue(logos.names_merchant("Pizza Comet | Order online", "Pizza Comet"))
        self.assertTrue(logos.names_merchant("Costbox Wholesale", "COSTBOX #1234"))

    def test_hosts(self):
        self.assertTrue(logos.plaid_logo_ok("https://plaid-merchant-logos.plaid.com/x_1.png"))
        for bad in ("http://plaid-merchant-logos.plaid.com/x.png", "https://plaid.com.evil.net/x.png", "https://evilplaid.com/x.png",
                    f"https://{USERINFO}a.plaid.com/x.png", "https://a.plaid.com:8443/x.png", None, 3):
            self.assertFalse(logos.plaid_logo_ok(bad), bad)
        self.assertTrue(logos.same_site("https://img.freshmart.com/a.png", "freshmart.com"))
        self.assertFalse(logos.same_site("https://freshmart.com.evil.net/a.png", "freshmart.com"))
        self.assertFalse(logos.same_site("http://freshmart.com/a.png", "freshmart.com"))
        self.assertEqual(logos.site_domain("https://www.FreshMart.com/x"), "freshmart.com")
        self.assertIsNone(logos.site_domain("not a site"))

    def test_raster_only(self):
        self.assertEqual(logos.raster(png()), "png")
        self.assertEqual(logos.raster(jpg()), "jpg")
        self.assertEqual(logos.dims(jpg(120, 80)), (120, 80))
        webp = b"RIFF" + struct.pack("<I", 30) + b"WEBPVP8X" + b"\x00" * 8 + (63).to_bytes(3, "little") + (63).to_bytes(3, "little")
        self.assertEqual(logos.raster(webp), "webp")
        for bad in (b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"\x00\x00\x01\x00ico", b"<html>", png(513, 64), png(0, 64),
                    png(64, 64, pad=logos.MAX_BYTES)):
            self.assertIsNone(logos.raster(bad), bad[:12])

    def test_merchants_skip_money_movement(self):
        rows = [tx("cafe", "Example Coffee Co", logo="https://plaid-merchant-logos.plaid.com/c.png", site="examplecoffeeco.com"), tx("cafe", "Example Coffee Co"),
                tx("cafe", "Example Coffee Co", logo="https://evil.example/c.png"),
                tx("pay", "Acme Payroll", role="income", cents=500000), tx("zel", "Zelle Transfer", role="transfer"),
                tx("atm", "Synthetic Cash Machine"), tx("fee", "Synthetic Service Fee")]
        with mock.patch("moneyhub_oss.engine.is_spend", lambda t: t["role"] not in ("income", "transfer")):
            ms = logos.merchants(rows)
        self.assertEqual([m["key"] for m in ms], ["cafe"])
        self.assertEqual((ms[0]["logo_url"], ms[0]["website"]), ("https://plaid-merchant-logos.plaid.com/c.png", "examplecoffeeco.com"))


class Job(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "hub"
        self.data.mkdir(mode=0o700)
        self.spend = mock.patch("moneyhub_oss.engine.is_spend", lambda t: t["role"] not in ("income", "transfer"))
        self.spend.start()

    def tearDown(self):
        self.spend.stop()
        self.tmp.cleanup()

    def test_fetching_is_off_unless_enabled(self):
        txns = [{"merchant_key": "acme", "merchant": "Acme", "name": "ACME", "amount_cents": -500, "role": "shopping", "date": "2030-06-01"}]
        with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(logos, "http_get", side_effect=AssertionError("network")):
            os.environ.pop("MONEYHUB_LOGOS", None)
            res = logos.run(txns, self.data)
            self.assertEqual(res["merchants"], 0)
            self.assertIn("MONEYHUB_LOGOS=1", res["disabled"])
            self.assertFalse((self.data / "logos").exists())
            self.assertFalse(logos.enabled())
            os.environ["MONEYHUB_LOGOS"] = "1"
            self.assertTrue(logos.enabled())

    def man(self):
        return json.loads((self.data / "logos" / "manifest.json").read_text())

    def test_plaid_logo_first_then_own_site_and_cache(self):
        plaid = "https://plaid-merchant-logos.plaid.com/cafe_1.png"
        web = FakeWeb({
            plaid: (plaid, png(), "image/png"),
            "https://freshmart.com/": ("https://freshmart.com/", home("FreshMart: groceries", '<link rel="icon" href="https://cdn.other.net/x.png">'
                                                                       '<link rel="apple-touch-icon" sizes="180x180" href="/t.png">'), "text/html"),
            "https://freshmart.com/t.png": ("https://freshmart.com/t.png", jpg(180, 180), "image/jpeg"),
            "https://parkedname.com/": ("https://parkedname.com/", home("parkedname.com is for sale"), "text/html"),
        })
        rows = [tx("cafe", "Example Coffee Co", logo=plaid, site="examplecoffeeco.com"), tx("fresh", "FreshMart"), tx("parked", "Parked Name"),
                tx("pay", "Acme Payroll", role="income", cents=9000)]
        res = logos.run(rows, self.data, get=web)
        self.assertEqual(res, {"merchants": 3, "found": 2, "miss": 1, "with_logo": 2})
        self.assertNotIn("https://examplecoffeeco.com/", web.asked, "Plaid's logo wins: the merchant's site is not asked")
        self.assertNotIn("https://cdn.other.net/x.png", web.asked, "an off-site icon is never requested")
        self.assertFalse(any("acme" in u for u in web.asked), "income is never looked up")
        man = self.man()
        self.assertEqual(man["cafe"]["file"], logos.file_for("cafe", "png"))
        self.assertEqual(man["cafe"]["source"], "plaid")
        self.assertEqual(man["fresh"]["file"], logos.file_for("fresh", "jpg"))
        self.assertNotIn("file", man["parked"])
        d = self.data / "logos"
        self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        for f in d.iterdir():
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f.name)
        web.asked.clear()
        self.assertEqual(logos.run(rows, self.data, get=web), {"merchants": 3, "cached": 3, "with_logo": 2})
        self.assertEqual(web.asked, [])
        logos.run(rows, self.data, get=web, retry=True)
        self.assertEqual(web.asked, ["https://parkedname.com/"], "the parked page fails the title check before any icon is asked")
        self.assertEqual(logos.index(self.data), {"cafe": f"/logos/{man['cafe']['file']}", "fresh": f"/logos/{man['fresh']['file']}"})

    def test_bad_plaid_logo_falls_to_the_site_and_offsite_redirects_miss(self):
        plaid = "https://plaid-merchant-logos.plaid.com/x.svg"
        web = FakeWeb({
            plaid: (plaid, b"<svg/>", "image/svg+xml"),
            "https://examplecoffeeco.com/": ("https://examplecoffeeco.com/", home("Example Coffee Co"), "text/html"),
            "https://examplecoffeeco.com/apple-touch-icon.png": ("https://examplecoffeeco.com/apple-touch-icon.png", png(), "image/png"),
            "https://jumpwell.com/": ("https://elsewhere.net/", home("Jumpwell"), "text/html"),
        })
        rows = [tx("cafe", "Example Coffee Co", logo=plaid, site="www.examplecoffeeco.com"), tx("hop", "Jumpwell"),
                tx("odd", "Odd Shop", logo="https://logo.clearbit.com/odd.com")]
        logos.run(rows, self.data, get=web)
        man = self.man()
        self.assertEqual((man["cafe"]["source"], man["cafe"]["tried"]), ("website", ["plaid", "website"]))
        self.assertEqual(man["hop"]["miss"], "left the site")
        self.assertNotIn("https://logo.clearbit.com/odd.com", web.asked, "no third-party logo service, ever")

    def test_override_map(self):
        (self.data / logos.OVERRIDES).write_text(json.dumps({"cafe": None, "kwik": "zippymart.com"}))
        web = FakeWeb({"https://zippymart.com/": ("https://zippymart.com/", home("Zippy Mart"), "text/html"),
                       "https://zippymart.com/apple-touch-icon.png": ("https://zippymart.com/apple-touch-icon.png", png(), "image/png")})
        rows = [tx("cafe", "Example Coffee Co", logo="https://plaid-merchant-logos.plaid.com/c.png"), tx("kwik", "Zippy Mart #42")]
        res = logos.run(rows, self.data, get=web)
        self.assertEqual(res["found"], 1)
        self.assertEqual(web.asked[0], "https://zippymart.com/")
        self.assertFalse(any("plaid" in u for u in web.asked), "your null beats Plaid's logo")
        self.assertEqual(self.man()["cafe"]["miss"], "override: no logo")

    def test_an_override_after_a_fetch_replaces_the_cached_logo(self):
        web = FakeWeb({"https://wrongshop.com/": ("https://wrongshop.com/", home("Wrong Shop"), "text/html"),
                       "https://wrongshop.com/apple-touch-icon.png": ("https://wrongshop.com/apple-touch-icon.png", png(), "image/png")})
        rows = [tx("wrong-shop", "Wrong Shop"), tx("other", "Other Shop")]
        self.assertEqual(logos.run(rows, self.data, get=web)["with_logo"], 1)
        old = self.man()["wrong-shop"]["file"]
        self.assertIn("wrong-shop", logos.index(self.data))
        for override in (None, "elsewhere.com"):
            (self.data / logos.OVERRIDES).write_text(json.dumps({"wrong-shop": override}))
            res = logos.run(rows, self.data, get=web)
            self.assertEqual(res["with_logo"], 0, override)
            self.assertNotIn("file", self.man()["wrong-shop"])
            self.assertNotIn("wrong-shop", logos.index(self.data))
            self.assertFalse((self.data / "logos" / old).exists())
            self.assertIsNone(logos.cached_file(self.data, old))
            (self.data / logos.OVERRIDES).write_text("{}")
            self.assertEqual(logos.run(rows, self.data, get=web)["with_logo"], 1)

    def test_max_counts_new_tries_so_a_rerun_goes_further(self):
        web = FakeWeb({})
        rows = [tx("one", "One Shop"), tx("one", "One Shop"), tx("two", "Two Shop"), tx("three", "Three Shop")]
        self.assertEqual(logos.run(rows, self.data, get=web, max_n=1).get("miss"), 1)
        self.assertEqual(set(self.man()), {"one"})
        res = logos.run(rows, self.data, get=web, max_n=1)
        self.assertEqual((res.get("cached"), res.get("miss")), (1, 1))
        self.assertEqual(set(self.man()), {"one", "two"})

    def test_max_skips_cached_merchants_before_taking_n(self):
        web = FakeWeb({})
        rows = [tx(k, f"{k.upper()} Shop") for k, n in (("a", 5), ("b", 4), ("c", 3), ("d", 2), ("e", 1)) for _ in range(n)]
        logos.run([t for t in rows if t["merchant_key"] in "ace"], self.data, get=web, max_n=10)
        self.assertEqual(set(self.man()), {"a", "c", "e"})
        res = logos.run(rows, self.data, get=web, max_n=1, dry_run=True)
        self.assertEqual((res["merchants"], res.get("cached"), res.get("would_try"), res.get("left")), (5, 3, 1, 1))
        res = logos.run(rows, self.data, get=web, max_n=1)
        self.assertEqual((res.get("cached"), res.get("miss"), res.get("left")), (3, 1, 1))
        self.assertEqual(set(self.man()), {"a", "b", "c", "e"})
        res = logos.run(rows, self.data, get=web, max_n=1)
        self.assertEqual((res.get("cached"), res.get("miss"), res.get("left")), (4, 1, None))
        self.assertEqual(set(self.man()), {"a", "b", "c", "d", "e"})

    def test_max_help_says_cached_ones_are_skipped_first(self):
        import contextlib, io
        from moneyhub_oss import cli
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            cli.main(["logos-fetch", "--help"])
        self.assertIn("cached ones are skipped before N is counted", " ".join(buf.getvalue().split()))

    def test_dry_run_touches_nothing(self):
        web = FakeWeb({})
        self.assertEqual(logos.run([tx("cafe", "Example Coffee Co")], self.data, get=web, dry_run=True),
                         {"merchants": 1, "would_try": 1, "with_logo": 0})
        self.assertEqual(web.asked, [])
        self.assertFalse((self.data / "logos" / "manifest.json").exists())

    def test_cached_file_reads_hashed_names_only(self):
        d = logos.cache_dir(self.data)
        good = logos.file_for("cafe", "png")
        (d / good).write_bytes(png())
        (d / "0123456789abcdef.png").write_bytes(b"<svg/>")
        (self.data / "secret.png").write_bytes(png())
        os.symlink(self.data / "secret.png", d / "fedcba9876543210.png")
        self.assertEqual(logos.cached_file(self.data, good), (png(), "image/png"))
        for name in ("0123456789abcdef.png", "fedcba9876543210.png", "../secret.png", "manifest.json", good.upper(), good + "x", "x.svg"):
            self.assertIsNone(logos.cached_file(self.data, name), name)

    def test_cli_on_the_fixture_prints_counts_only(self):
        money = Path(self.tmp.name) / "money.sqlite"
        fixture.build(money, AS_OF)
        con = sqlite3.connect(money)
        con.execute("ALTER TABLE transactions ADD COLUMN logo_url TEXT")
        con.execute("ALTER TABLE transactions ADD COLUMN website TEXT")
        con.execute("UPDATE transactions SET logo_url='https://plaid-merchant-logos.plaid.com/a.png' WHERE merchant_name IS NOT NULL")
        con.commit()
        con.close()
        self.spend.stop()
        web = FakeWeb({"https://plaid-merchant-logos.plaid.com/a.png": ("https://plaid-merchant-logos.plaid.com/a.png", png(), "image/png")})
        from moneyhub_oss import cli
        env = {"MONEYHUB_BANK_DB": str(money), "MONEYHUB_DATA_DIR": str(self.data), "MONEYHUB_TODAY": AS_OF.isoformat(), "MONEYHUB_LOGOS": "1"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), mock.patch.object(logos, "http_get", web), contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["logos-fetch", "--max", "8"]), 0)
        self.spend.start()
        line = out.getvalue().strip().splitlines()[-1]
        self.assertTrue(line.startswith("logos-fetch {"), line)
        res = json.loads(line.split(" ", 1)[1])
        self.assertEqual(res["found"], 8)
        self.assertEqual(set(res), {"merchants", "found", "left", "with_logo"})
        self.assertEqual(res["merchants"], res["found"] + res["left"])
        hub = Hub(Config(bank_db=money, data_dir=self.data, no_auth=True))
        try:
            self.assertEqual(len(hub.handle("GET", "/api/logos", {}, None)[1]["logos"]), 8)
        finally:
            hub.close()


class Static(unittest.TestCase):
    def test_only_the_cli_job_fetches(self):
        for f in ("server.py", "api.py"):
            src = (ROOT / "moneyhub_oss" / f).read_text()
            self.assertNotIn("urllib.request", src, f)
            self.assertNotIn("logos.run", src, f)
            self.assertNotIn("http_get", src, f)
        self.assertIn("logos.run(", (ROOT / "moneyhub_oss" / "cli.py").read_text())
        self.assertNotIn("clearbit", (ROOT / "moneyhub_oss" / "logos.py").read_text().lower())


class Serve(ServerCase):
    no_auth = False

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        data = cls.srv.app.cfg.data_dir
        d = logos.cache_dir(data)
        cls.name = logos.file_for("beancafe", "png")
        (d / cls.name).write_bytes(png())
        (d / "manifest.json").write_text(json.dumps({"beancafe": {"file": cls.name}, "gone": {"file": "aaaaaaaaaaaaaaaa.png"}, "miss": {"miss": "x"}}))

    def test_logos_behind_sign_in(self):
        self.assertEqual(self.req("GET", f"/logos/{self.name}", cookie=False)[0], 401)
        self.assertEqual(self.req("GET", "/api/logos", cookie=False)[0], 401)
        self.srv.app.limiter.hits.clear()
        st, _, h = self.req("POST", "/api/login", {"pin": self.pin}, cookie=False)
        self.assertEqual(st, 200)
        type(self).cookie = h["set-cookie"].split(";")[0]
        st, body, h = self.req("GET", f"/logos/{self.name}")
        self.assertEqual((st, body, h["content-type"]), (200, png(), "image/png"))
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(self.req("GET", "/api/logos")[1], {"logos": {"beancafe": f"/logos/{self.name}"}})
        for bad in ("/logos/manifest.json", "/logos/aaaaaaaaaaaaaaaa.png", "/logos/..%2Fhub.sqlite", "/logos/x.svg"):
            self.assertEqual(self.req("GET", bad)[0], 404, bad)
        self.assertEqual(self.req("POST", f"/logos/{self.name}", {})[0], 405)


if __name__ == "__main__":
    unittest.main()
