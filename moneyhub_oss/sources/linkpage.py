
import ipaddress
import json
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

EXPIRY_SECONDS = 600
PUBLIC_TOKEN_RE = re.compile(r"^public-(sandbox|production)-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                             r"[0-9a-f]{4}-[0-9a-f]{12}$")
LINK_JS = "https://cdn.plaid.com/link/v2/stable/link-initialize.js"


class LinkPageError(Exception):
    pass


def check_bind(ip: str) -> str:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        raise LinkPageError(f"not an IP address: {ip!r}") from None
    if addr.is_unspecified or not (addr.is_private or addr.is_loopback):
        raise LinkPageError(f"refusing to serve on {ip}: only a private-network or loopback address")
    return str(addr)


def page_html(link_token: str, done_path: str, nonce: str) -> str:
    cfg = json.dumps({"token": link_token, "done": done_path, "nonce": nonce}).replace("<", "\\u003c")
    return f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Connect a bank</title>
<meta name="referrer" content="no-referrer">
<script src="{LINK_JS}"></script></head>
<body style="font:16px system-ui;margin:2rem;max-width:36rem">
<h1>Connect a bank (read-only)</h1><p id="s">Opening Plaid…</p>
<button id="b" type="button">Open Plaid again</button>
<script id="c" type="application/json">{cfg}</script>
<script>
const c = JSON.parse(document.getElementById('c').textContent);
const s = document.getElementById('s');
const h = Plaid.create({{
  token: c.token,
  onSuccess: (public_token, md) => {{
    s.textContent = 'Saving…';
    fetch(c.done, {{method: 'POST', headers: {{'Content-Type': 'application/json'}},
      body: JSON.stringify({{nonce: c.nonce, public_token,
        institution: (md && md.institution && md.institution.institution_id) || null}})}})
      .then(r => s.textContent = r.ok ? 'Connected. You can close this page.' : 'Save failed (' + r.status + ').')
      .catch(() => s.textContent = 'Save failed.');
  }},
  onExit: (err) => {{ s.textContent = err ? 'Plaid closed with an error; try again.' : 'Closed.'; }},
}});
document.getElementById('b').onclick = () => h.open();
h.open();
</script></body></html>"""


def serve_once(link_token: str, bind_ip: str, port: int = 0, *,
               expiry: float = EXPIRY_SECONDS, on_ready=None) -> dict:
    bind_ip = check_bind(bind_ip)
    path = "/" + secrets.token_urlsafe(24)
    done_path = path + "/done"
    nonce = secrets.token_urlsafe(24)
    body = page_html(link_token, done_path, nonce).encode()
    result: dict = {}
    finished = threading.Event()
    deadline = time.monotonic() + expiry

    class Handler(BaseHTTPRequestHandler):
        server_version = "money-link"
        sys_version = ""

        def log_message(self, *args):
            pass

        def _reply(self, code: int, payload: bytes = b"", ctype: str = "text/plain; charset=utf-8"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path != path:
                return self._reply(404, b"not found")
            if finished.is_set() or time.monotonic() > deadline:
                return self._reply(410, b"this link page is used up or expired")
            self._reply(200, body, "text/html; charset=utf-8")

        def do_POST(self):
            if self.path != done_path:
                return self._reply(404, b"not found")
            if finished.is_set() or time.monotonic() > deadline:
                return self._reply(410, b"used up or expired")
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 4096)
                data = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._reply(400, b"bad request")
            if not isinstance(data, dict) or not secrets.compare_digest(
                    str(data.get("nonce", "")).encode(), nonce.encode()):
                return self._reply(403, b"forbidden")
            token = str(data.get("public_token", ""))
            if not PUBLIC_TOKEN_RE.fullmatch(token):
                return self._reply(400, b"bad token")
            inst = data.get("institution")
            result.update(public_token=token,
                          institution=inst if isinstance(inst, str) and len(inst) < 64 else None)
            finished.set()
            self._reply(200, b"ok")

    server = ThreadingHTTPServer((bind_ip, port), Handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
    thread.start()
    try:
        host, real_port = server.server_address[:2]
        if on_ready:
            on_ready(f"http://{host}:{real_port}{path}")
        finished.wait(max(0.0, deadline - time.monotonic()))
    finally:
        server.shutdown()
        server.server_close()
    if not result:
        raise LinkPageError("the link page expired after 10 minutes without a bank being linked")
    return result
