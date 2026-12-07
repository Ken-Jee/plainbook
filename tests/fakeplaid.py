
import json
import random
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CLIENT_ID = "5f0e1d2c3b4a596877665544"
SECRET = "0a1b2c3d4e5f60718293a4b5c6d7e8"
INSTITUTION = "ins_109508"
INSTITUTION_NAME = "First Platypus Bank"
PAGE = 50
ACCOUNTS = [
    {"account_id": "acc_chk_" + "A" * 29, "name": "Plaid Checking", "official_name": "Plaid Gold Standard 0% Interest Checking",
     "type": "depository", "subtype": "checking", "mask": "0000",
     "balances": {"current": 110.0, "available": 100.0, "limit": None, "iso_currency_code": "USD"}},
    {"account_id": "acc_cc_" + "B" * 30, "name": "Plaid Credit Card", "official_name": "Plaid Diamond 12.5% APR Interest Credit Card",
     "type": "credit", "subtype": "credit card", "mask": "3333",
     "balances": {"current": 410.0, "available": None, "limit": 2000.0, "iso_currency_code": "USD"}},
]


_LOGOS = {
    "Uber": {"logo_url": "https://plaid-merchant-logos.plaid.com/uber_1060.png", "website": "uber.com"},
    "Bean Cafe": {"logo_url": None, "website": None, "counterparties": [
        {"name": "Bean Cafe", "type": "merchant", "logo_url": "https://plaid-counterparty-logos.plaid.com/beancafe_956.png",
         "website": "www.beancafe.com"}]},
}


def _txn(i: int, rng: random.Random, pending: bool = False) -> dict:
    acct = ACCOUNTS[i % 2]["account_id"]
    d = date(2026, 10, 9) - timedelta(days=rng.randint(0, 729) if not pending else 0)
    merchant = rng.choice(["Uber", "Bean Cafe", "KFC", "United Airlines", "Touchstone Climbing", "SparkFun"])
    return {
        "transaction_id": f"txn_{i:05d}_{uuid.UUID(int=rng.getrandbits(128)).hex[:20]}",
        "account_id": acct, "date": d.isoformat(), "authorized_date": d.isoformat(),
        "amount": round(rng.uniform(1, 500), 2), "iso_currency_code": "USD",
        "unofficial_currency_code": None, "name": f"{merchant.upper()} 0723", "merchant_name": merchant,
        "pending": pending, "pending_transaction_id": None, "payment_channel": "in store",
        "personal_finance_category": {"primary": "GENERAL_MERCHANDISE", "detailed": "GENERAL_MERCHANDISE_OTHER"},
        **_LOGOS.get(merchant, {"logo_url": None, "website": None}),
    }


class FakePlaid:
    def __init__(self, seed: int = 7):
        self.rng = random.Random(seed)
        self.changes: list[tuple[str, dict]] = []
        self.requests: list[str] = []
        self.unknown: list[str] = []
        self.public: dict[str, str] = {}
        self.access: dict[str, str] = {}
        self.link_tokens: list[str] = []
        self.link_bodies: list[dict] = []
        self.link_expiry = timedelta(hours=4)
        self.issued: list[str] = []
        self.link_access: str | None = None
        self.fail_on_request: int | None = None
        self.on_request = None
        self._n = 0
        self._lock = threading.Lock()

    def add(self, n: int, pending: bool = False) -> list[dict]:
        out = []
        for _ in range(n):
            t = _txn(self._n, self.rng, pending)
            self._n += 1
            self.changes.append(("add", t))
            out.append(t)
        return out

    def modify(self, txn_id: str, **fields) -> None:
        t = dict(self.state()[txn_id], **fields)
        self.changes.append(("mod", t))

    def remove(self, txn_id: str) -> None:
        self.changes.append(("rem", self.state()[txn_id]))

    def post_pending(self, txn_id: str) -> dict:
        p = self.state()[txn_id]
        posted = dict(p, transaction_id=p["transaction_id"] + "P", pending=False,
                      pending_transaction_id=p["transaction_id"])
        self.changes.append(("rem", p))
        self.changes.append(("add", posted))
        return posted

    def state(self, upto: int | None = None) -> dict:
        s: dict[str, dict] = {}
        for op, t in self.changes[:upto]:
            if op == "rem":
                s.pop(t["transaction_id"], None)
            else:
                s[t["transaction_id"]] = t
        return s

    def start(self) -> "FakePlaid":
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                fake.requests.append("GET " + self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "https://example.com/")
                    self.end_headers()
                    return
                fake.unknown.append("GET " + self.path)
                self._json(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
                fake.requests.append("POST " + self.path)
                if fake.on_request:
                    fake.on_request(self.path)
                if (self.headers.get("PLAID-CLIENT-ID") != CLIENT_ID
                        or self.headers.get("PLAID-SECRET") != SECRET):
                    return self._json(400, {"error_type": "INVALID_INPUT", "error_code": "INVALID_API_KEYS",
                                            "error_message": "invalid client_id or secret provided",
                                            "request_id": "req1"})
                with fake._lock:
                    code, obj = fake.handle(self.path, body)
                self._json(code, obj)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _item_for(self, body):
        return self.access.get(body.get("access_token", ""))

    def handle(self, path: str, body: dict):
        bad_token = (400, {"error_type": "INVALID_INPUT", "error_code": "INVALID_ACCESS_TOKEN",
                           "error_message": "bad token", "request_id": "req2"})
        if path == "/sandbox/public_token/create":
            tok = f"public-sandbox-{uuid.uuid4()}"
            self.public[tok] = body["institution_id"]
            self.issued.append(tok)
            return 200, {"public_token": tok, "request_id": "r"}
        if path == "/link/token/create":
            self.link_bodies.append(body)
            if "access_token" in body and body["access_token"] not in self.access:
                return bad_token
            self.link_access = body.get("access_token")
            tok = f"link-sandbox-{uuid.uuid4()}"
            self.link_tokens.append(tok)
            self.issued.append(tok)
            exp = (datetime.now(timezone.utc) + self.link_expiry).strftime("%Y-%m-%dT%H:%M:%SZ")
            return 200, {"link_token": tok, "expiration": exp, "request_id": "r"}
        if path == "/item/public_token/exchange":
            if body.get("public_token") not in self.public:
                return 400, {"error_type": "INVALID_INPUT", "error_code": "INVALID_PUBLIC_TOKEN",
                             "error_message": "bad", "request_id": "r"}
            self.public.pop(body["public_token"])
            tok = f"access-sandbox-{uuid.uuid4()}"
            item_id = self.access.get(self.link_access) if self.link_access else None
            if not item_id:
                item_id = "item" + uuid.uuid4().hex[:33]
            self.access[tok] = item_id
            self.issued.append(tok)
            return 200, {"access_token": tok, "item_id": item_id, "request_id": "r"}
        item_id = self._item_for(body)
        if not item_id:
            return bad_token
        if path == "/item/get":
            return 200, {"item": {"item_id": item_id, "institution_id": INSTITUTION,
                                  "institution_name": INSTITUTION_NAME, "error": None},
                         "status": {"transactions": {
                             "last_successful_update": datetime.now(timezone.utc).isoformat(),
                             "last_failed_update": None}}, "request_id": "r"}
        if path == "/accounts/get":
            return 200, {"accounts": ACCOUNTS, "item": {"item_id": item_id}, "request_id": "r"}
        if path == "/transactions/sync":
            return self._sync(body.get("cursor"))
        self.unknown.append("POST " + path)
        return 404, {"error_type": "INVALID_REQUEST", "error_code": "NOT_FOUND", "request_id": "r"}

    def _sync(self, cursor: str | None):
        if self.fail_on_request is not None:
            self.fail_on_request -= 1
            if self.fail_on_request == 0:
                self.fail_on_request = None
                self.add(1)
                return 400, {"error_type": "TRANSACTIONS_ERROR",
                             "error_code": "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
                             "error_message": "restart", "request_id": "r"}
        seq = len(self.changes)
        if not cursor or cursor.startswith("F"):
            start_seq, off = (seq, 0) if not cursor else map(int, cursor[1:].split(":"))
            if start_seq != seq:
                return 400, {"error_type": "TRANSACTIONS_ERROR",
                             "error_code": "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION",
                             "error_message": "restart", "request_id": "r"}
            rows = sorted(self.state(start_seq).values(), key=lambda t: t["transaction_id"])
            page = rows[off:off + PAGE]
            more = off + PAGE < len(rows)
            nxt = f"F{start_seq}:{off + PAGE}" if more else f"C{start_seq}"
            return 200, {"added": page, "modified": [], "removed": [], "next_cursor": nxt,
                         "has_more": more, "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE",
                         "request_id": "r"}
        pos = int(cursor[1:])
        ops = self.changes[pos:pos + PAGE]
        out = {"added": [], "modified": [], "removed": []}
        for op, t in ops:
            if op == "add":
                out["added"].append(t)
            elif op == "mod":
                out["modified"].append(t)
            else:
                out["removed"].append({"transaction_id": t["transaction_id"], "account_id": t["account_id"]})
        nxt = pos + len(ops)
        return 200, {**out, "next_cursor": f"C{nxt}", "has_more": nxt < len(self.changes),
                     "transactions_update_status": "HISTORICAL_UPDATE_COMPLETE", "request_id": "r"}
