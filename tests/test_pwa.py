from __future__ import annotations

import http.client
import json
import os
import re
import struct
import tempfile
import threading
import unittest
from datetime import date
from pathlib import Path

from moneyhub_oss import fixture
from moneyhub_oss.config import Config
from moneyhub_oss.server import STATIC, make_server

AS_OF = date(2030, 6, 15)
MANIFEST = json.loads((STATIC / "manifest.webmanifest").read_text())
INDEX = (STATIC / "index.html").read_text()
SW = (STATIC / "sw.js").read_text()


def png_size(name: str) -> tuple[int, int]:
    raw = (STATIC / name.lstrip("/")).read_bytes()
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", f"{name} is not a PNG"
    return struct.unpack(">II", raw[16:24])


class Manifest(unittest.TestCase):
    def test_it_is_installable(self):
        for key in ("name", "short_name", "start_url", "scope", "display", "background_color", "theme_color"):
            self.assertTrue(MANIFEST.get(key), key)
        self.assertIn(MANIFEST["display"], ("standalone", "fullscreen", "minimal-ui"))
        self.assertTrue(MANIFEST["start_url"].startswith("/"))

    def test_every_declared_icon_ships_at_the_declared_size(self):
        icons = MANIFEST["icons"]
        self.assertTrue(icons)
        for icon in icons:
            self.assertEqual(icon["type"], "image/png")
            self.assertTrue((STATIC / icon["src"].lstrip("/")).is_file(), icon["src"])
            want = tuple(int(n) for n in icon["sizes"].split("x"))
            self.assertEqual(png_size(icon["src"]), want, icon["src"])
        self.assertTrue(any(i["purpose"] == "any maskable" for i in icons), "needs a maskable icon")


class Shell(unittest.TestCase):
    def test_the_page_wires_the_manifest_and_icons(self):
        self.assertRegex(INDEX, r'rel="manifest"\s+href="/manifest\.webmanifest"')
        self.assertRegex(INDEX, r'rel="apple-touch-icon"\s+href="/apple-touch-icon\.png"')
        self.assertIn('content="width=device-width', INDEX)
        self.assertGreaterEqual(len(re.findall(r'name="theme-color"', INDEX)), 2, "light and dark")
        self.assertTrue((STATIC / "apple-touch-icon.png").is_file())

    def test_the_service_worker_precaches_files_that_exist(self):
        shell = SW.split("const SHELL = [", 1)[1].split("];", 1)[0]
        entries = re.findall(r'"([^"]+)"', shell)
        self.assertIn("/", entries)
        self.assertIn("/manifest.webmanifest", entries)
        for entry in entries:
            name = Path(entry.split("?", 1)[0].lstrip("/") or "index.html")
            self.assertTrue((STATIC / name).is_file(), f"{entry} is precached but not on disk")

    def test_the_service_worker_handles_the_lifecycle_and_skips_the_api(self):
        for marker in ("addEventListener(\"install\"", "addEventListener(\"activate\"", "addEventListener(\"fetch\"",
                       "addEventListener(\"push\"", "addEventListener(\"notificationclick\""):
            self.assertIn(marker, SW)
        self.assertIn('"/api/"', SW)
        self.assertIn("__VERSION__", SW)


class Served(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        money = root / "money.sqlite"
        fixture.build(money, AS_OF)
        os.environ["MONEYHUB_TODAY"] = AS_OF.isoformat()
        cfg = Config(bank_db=money, data_dir=root / "hub", no_auth=True, bind="127.0.0.1", port=0, bank_source="demo")
        cls.srv = make_server(cfg)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.srv.app.hub.close()
        os.environ.pop("MONEYHUB_TODAY", None)
        cls.tmp.cleanup()

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path)
        r = c.getresponse()
        body = r.read()
        out = (r.status, body, {k.lower(): v for k, v in r.getheaders()})
        c.close()
        return out

    def test_the_manifest_is_served_with_its_own_type(self):
        st, body, h = self.get("/manifest.webmanifest")
        self.assertEqual(st, 200)
        self.assertEqual(h["content-type"], "application/manifest+json")
        self.assertEqual(json.loads(body)["name"], MANIFEST["name"])

    def test_the_worker_is_served_for_the_whole_scope_and_with_no_template_left(self):
        st, body, h = self.get("/sw.js")
        self.assertEqual(st, 200)
        self.assertEqual(h["service-worker-allowed"], "/")
        self.assertTrue(h["content-type"].startswith("text/javascript"))
        self.assertNotIn(b"__VERSION__", body)

    def test_the_icons_are_served_as_png(self):
        for path in ("/icon-192.png", "/icon-512.png", "/apple-touch-icon.png"):
            st, body, h = self.get(path)
            self.assertEqual(st, 200, path)
            self.assertEqual(h["content-type"], "image/png")
            self.assertEqual(body[:8], b"\x89PNG\r\n\x1a\n")

    def test_the_app_shell_links_the_manifest(self):
        st, body, h = self.get("/")
        self.assertEqual(st, 200)
        self.assertTrue(h["content-type"].startswith("text/html"))
        self.assertIn(b'rel="manifest"', body)


if __name__ == "__main__":
    unittest.main()
