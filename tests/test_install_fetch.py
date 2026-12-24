"""install.sh's wget path (a computer without curl), against real local https and http servers."""
from __future__ import annotations

import datetime
import functools
import http.server
import ipaddress
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "install.sh").read_text().rsplit('main "$@"', 1)[0] + "}\n"
GNU = "wget() { command wget --ca-certificate=cert.pem --no-hsts --tries=1 \"$@\"; }\n"
BUSYBOX = "wget() { busybox wget --no-check-certificate \"$@\"; }\n"


def certificate(folder: Path) -> ssl.SSLContext:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), True).sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    (folder / "cert.pem").write_bytes(pem)
    (folder / "key.pem").write_bytes(pem + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "key.pem")
    return context


class Handler(http.server.BaseHTTPRequestHandler):
    """/file is the file, /to-https and /to-http redirect to it, /loop redirects to itself."""

    def __init__(self, ports, *args):
        self.ports = ports
        super().__init__(*args)

    def do_GET(self):
        https, plain = (f"{s}://127.0.0.1:{p}" for s, p in zip(("https", "http"), self.ports))
        to = {"/to-https": f"{https}/file", "/to-http": f"{plain}/file", "/loop": f"{https}/loop"}.get(self.path)
        self.send_response(302 if to else 200 if self.path == "/file" else 404)
        if to:
            self.send_header("Location", to)
        body = b"" if to else b"the file"
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class Wget(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        ports: list[int] = []
        for secure in (True, False):
            server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Handler, ports))
            if secure:
                server.socket = certificate(self.dir).wrap_socket(server.socket, server_side=True)
            ports.append(server.server_port)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
        self.https, self.plain = f"https://127.0.0.1:{ports[0]}", f"http://127.0.0.1:{ports[1]}"

    def fetch(self, wget: str, url: str, before: str = "") -> tuple[bool, str]:
        script = SCRIPT + wget + 'have() { [ "$1" != curl ] && command -v "$1" >/dev/null 2>&1; }\n' + before + 'fetch "$1" out && echo fetched'
        got = subprocess.run(["sh", "-c", script, "sh", url], cwd=self.dir, capture_output=True, text=True, timeout=60)
        out = self.dir / "out"
        return "fetched" in got.stdout and out.read_text() == "the file", got.stderr

    def gnu(self):
        self.version = subprocess.run(["wget", "--version"], capture_output=True, text=True).stdout if shutil.which("wget") else ""
        if "GNU Wget" not in self.version:
            self.skipTest("needs GNU wget, 1 or 2")

    def test_it_follows_a_redirect_to_https(self):
        self.gnu()
        for path in ("/file", "/to-https"):
            self.assertEqual(self.fetch(GNU, self.https + path), (True, ""), path)

    def test_it_stops_at_a_redirect_to_plain_http(self):
        self.gnu()
        got, said = self.fetch(GNU, self.https + "/to-http")
        self.assertFalse(got, "downloaded over plain http")
        if "Wget2" not in self.version:
            self.assertIn("not https", said)

    def test_a_missing_file_and_a_redirect_without_end_fail(self):
        self.gnu()
        for path in ("/missing", "/loop"):
            self.assertFalse(self.fetch(GNU, self.https + path)[0], path)

    def test_a_test_server_may_use_plain_http(self):
        self.gnu()
        self.assertTrue(self.fetch(GNU, self.plain + "/to-http", "PLAINBOOK_DOWNLOAD_BASE=x\n")[0])

    @unittest.skipUnless(shutil.which("busybox"), "needs busybox")
    def test_busybox_wget_still_downloads(self):
        self.assertTrue(self.fetch(BUSYBOX, self.https + "/to-https")[0])


if __name__ == "__main__":
    unittest.main()
