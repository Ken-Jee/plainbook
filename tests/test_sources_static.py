
import ast
import re
import unittest
from pathlib import Path

from moneyhub_oss.sources import net

PKG = Path(__file__).resolve().parent.parent / "moneyhub_oss" / "sources"
NETWORK_MODULES = {"urllib.request", "http.client", "socket", "ssl", "requests", "httpx", "aiohttp",
                   "urllib3", "ftplib", "smtplib", "telnetlib", "asyncio", "websocket", "pycurl"}
SERVER_MODULES = {"http.server", "socketserver"}
FORBIDDEN = re.compile(r"/(auth/get|transactions/recurring|transfer|processor|payment_initiation|identity|accounts/balance/get"
                       r"|item/remove|signal|investments|liabilities)", re.I)
TOOLS = re.compile(r"\b(curl|wget|nc|ncat|socat|httpie)\b")


def modules():
    return sorted(PKG.glob("*.py"))


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield a.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            yield node.module
            for a in node.names:
                yield f"{node.module}.{a.name}"


class Static(unittest.TestCase):
    def test_only_net_imports_network_modules(self):
        for path in modules():
            names = set(imports(ast.parse(path.read_text())))
            net_hits = {n for n in names if n in NETWORK_MODULES or n.split(".")[0] in NETWORK_MODULES - {"ssl"}}
            srv_hits = {n for n in names if n in SERVER_MODULES or n.split(".")[0] == "socketserver"}
            with self.subTest(module=path.name):
                if path.name == "net.py":
                    continue
                self.assertEqual(net_hits, set(), f"{path.name} imports network modules")
                if path.name != "linkpage.py":
                    self.assertEqual(srv_hits, set(), f"{path.name} imports a server module")

    def test_plaid_call_sites_use_literal_allowlisted_paths(self):
        allowed = net.PLAID_PATHS | net.SANDBOX_PATHS
        sites = 0
        for path in modules():
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", None)
                if name in ("plaid_post", "check_plaid_request", "_send"):
                    if path.name == "net.py":
                        continue
                    with self.subTest(module=path.name, line=node.lineno):
                        self.assertNotEqual(name, "_send", "only net.py may call _send")
                        if name in ("plaid_post", "check_plaid_request"):
                            self.assertGreaterEqual(len(node.args), 2)
                            arg = node.args[1]
                            self.assertIsInstance(arg, ast.Constant, "path must be a literal")
                            self.assertIn(arg.value, allowed)
                            sites += 1
        self.assertEqual(sites, 6, "expected exactly the 6 known Plaid call sites in plaid.py")

    def test_no_money_moving_endpoint_named(self):
        for path in modules():
            text = path.read_text()
            if path.name == "net.py" and ast.get_docstring(ast.parse(text)):
                text = text.split('"""', 2)[2]
            with self.subTest(module=path.name):
                self.assertIsNone(FORBIDDEN.search(text), FORBIDDEN.search(text))
                self.assertIsNone(TOOLS.search(text), "no shelling out to network tools")
