#!/usr/bin/env python3
from __future__ import annotations

import argparse
import os
import sys
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def seed_subs(hub, as_of: date) -> dict:
    from datetime import timedelta
    from moneyhub_oss import entries, hubdb, subsuggest
    d = lambda n: (as_of + timedelta(days=n)).isoformat()
    rows = [
        {"label": "Notewise Writer", "amount_cents": 2000, "cadence": "monthly", "next_date": d(17), "kind": "subscription", "tags": ["work"],
         "category": "subscriptions.tech.ai", "match_key": "notewise", "basis": "your word; 12 charges since 2029-06, detected as a plan"},
        {"label": "Promptly", "amount_cents": 2000, "cadence": "monthly", "next_date": d(16), "kind": "subscription", "tags": ["work"],
         "category": "subscriptions.tech.software", "match_key": "promptly", "basis": "2 charges since 2030-05; the latest charge"},
        {"label": "Greenbin Trash", "amount_cents": 1120, "cadence": "monthly", "next_date": d(18), "kind": "bill", "tags": ["home"],
         "category": "utilities", "match_key": "greenbin waste", "basis": "12 charges since 2029-06; the amount moves, so this is the median of the last three"},
        {"label": "Gridmind Desk", "amount_cents": 3000, "cadence": "monthly", "next_date": d(9), "kind": "subscription", "tags": ["work"],
         "category": "subscriptions.tech.ai", "match_key": None, "basis": "your word", "price_source": "https://example.invalid/pricing · fetched 2030-06-15"},
    ]
    with hub.lock:
        n = subsuggest.store(hub.hub, rows, hubdb.now())
        hub.hub.execute("INSERT INTO bills(label, due_day, amount_cents, variable, category, source, created_at, updated_at, kind, cadence, next_date, "
                        "ends_on, tags, state, confirmed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("Muselink", int(d(-3)[8:10]), 1500, 0, "subscriptions.tech.ai", "manual", hubdb.now(), hubdb.now(), "subscription", "monthly",
                         d(-3), d(150), "work", "confirmed", hubdb.now()))
        tax = hubdb.load_taxonomy(hub.hub)
        for text in ("$14.50 lunch cash", "spent 22 on haircut yesterday"):
            entries.add(hub.hub, text, as_of, tax, {}, "cli", None, hubdb.now())
    hub._bump()
    return {"subs_demo": n["added"], "keyed": 1, "entries": 2}


def seed_trials(hub, as_of: date, which: str) -> dict:
    from moneyhub_oss import hubdb
    d = lambda n: (as_of + timedelta(days=n)).isoformat()
    ends = {"none": d(60), "upcoming": d(5), "converted": d(-9)}[which]
    nxt = ends if which != "converted" else d(21)
    with hub.lock:
        hub.hub.execute("INSERT INTO bills(label, due_day, amount_cents, variable, category, source, created_at, updated_at, kind, cadence, next_date, "
                        "state, confirmed_at, trial_state, trial_ends_on, basis) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        ("Streamly+", int(nxt[8:10]), 1499, 0, "subscriptions.media.streaming", "manual", hubdb.now(), hubdb.now(), "subscription",
                         "monthly", nxt, "confirmed", hubdb.now(), "confirmed", ends, "your word"))
    hub._bump()
    return {"trials_demo": which, "trial_ends_on": ends}


def _demo_png(rgb: tuple[int, int, int], mark: int, size: int = 96) -> bytes:
    import struct
    import zlib
    c, r = size / 2, size / 2
    raw = bytearray()
    for y in range(size):
        raw.append(0)
        for x in range(size):
            dx, dy = x - c + 0.5, y - c + 0.5
            d = (dx * dx + dy * dy) ** 0.5
            white = (mark == 0 and r * 0.32 < d < r * 0.52) or (mark == 1 and abs(dy) < r * 0.14 and abs(dx) < r * 0.5) or (mark == 2 and d < r * 0.3)
            raw += bytes((255, 255, 255) if white else rgb)
    chunk = lambda t, b: struct.pack(">I", len(b)) + t + b + struct.pack(">I", zlib.crc32(t + b) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 9)) + chunk(b"IEND", b""))


def seed_logos(hub, data_dir: Path) -> dict:
    import hashlib
    import json
    from moneyhub_oss import logos
    colours = [(0, 112, 74), (200, 16, 46), (0, 82, 155), (255, 153, 0), (110, 40, 160), (20, 20, 20), (0, 150, 160)]
    d = logos.cache_dir(data_dir)
    man, n = {}, 0
    for i, m in enumerate(logos.merchants(hub.data()["txns"])[:16]):
        if i % 3 == 2:
            man[m["key"]] = {"miss": "title does not name the merchant (or a parked page)", "tried": ["guess"]}
            continue
        f = logos.file_for(m["key"], "png")
        data = _demo_png(colours[n % len(colours)], n % 3) if i != 4 else b"<svg/>"
        (d / f).write_bytes(data)
        os.chmod(d / f, 0o600)
        man[m["key"]] = {"file": f, "source": "demo", "sha256": hashlib.sha256(data).hexdigest()}
        n += 1
    (d / logos.MANIFEST).write_text(json.dumps(man, indent=1))
    return {"logos_demo": n, "monograms": len(man) - n}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8152)
    ap.add_argument("--as-of", default=None)
    ap.add_argument("--pin", default=None)
    ap.add_argument("--dir", default=None, help="keep the stores here instead of a temp dir")
    ap.add_argument("--receipts", action="store_true", help="receipts on, with the synthetic receipts demo (one per state)")
    ap.add_argument("--push-demo", action="store_true", help="a synthetic public push key (the RFC 8291 example's) so Settings can turn notifications on")
    ap.add_argument("--folders-demo", action="store_true", help="the AI folder filled with synthetic data")
    ap.add_argument("--subs-demo", action="store_true", help="invented keyed-in subscriptions (four suggested, one confirmed with an end "
                    "date) and two manual entries")
    ap.add_argument("--trials-demo", choices=("none", "upcoming", "converted"), help="invented free trials for the banner states: none, one "
                                                                                       "converting in 5 days, or one that converted unanswered")
    ap.add_argument("--logos-demo", action="store_true", help="an invented company-logo cache (coloured tiles, no network): some "
                                                               "merchants with a logo, some with a monogram, one broken file")
    ap.add_argument("--fake-link", action="store_true", help="a stand-in for the bank-linking helper (synthetic only)")
    ap.add_argument("--statements-demo", action="store_true", help="invented bill statements (bill statements): one on a bill, one portal-only, "
                                                                   "one asking under Check these")
    a = ap.parse_args()
    from moneyhub_oss import fixture
    from moneyhub_oss.config import Config
    from moneyhub_oss.server import make_server
    as_of = date.fromisoformat(a.as_of) if a.as_of else date.today()
    os.environ["MONEYHUB_TODAY"] = as_of.isoformat()
    root = Path(a.dir) if a.dir else Path(tempfile.mkdtemp(prefix="mh-dev-"))
    root.mkdir(parents=True, exist_ok=True)
    c = fixture.build(root / "bank.sqlite", as_of)
    cfg = Config(bank_db=root / "bank.sqlite", data_dir=root / "hub", pin=a.pin, no_auth=not a.pin, bind="127.0.0.1", port=a.port, link_helper_env="1" if a.fake_link else "0",
                 receipts=a.receipts, receipts_min_free_mb=64 if a.receipts else 5120)
    srv = make_server(cfg)
    print(fixture.seed_hub(srv.app.hub, c["payday_anchor"]), flush=True)
    if a.folders_demo:
        print(seed_folders(srv.app.hub), flush=True)
    if a.statements_demo:
        print(seed_statements(srv.app.hub, root, as_of), flush=True)
    if a.subs_demo:
        print(seed_subs(srv.app.hub, as_of), flush=True)
    if a.trials_demo:
        print(seed_trials(srv.app.hub, as_of, a.trials_demo), flush=True)
    if a.logos_demo:
        print(seed_logos(srv.app.hub, cfg.data_dir), flush=True)
    if a.push_demo:
        from moneyhub_oss import notify
        notify.write_public_key(cfg.data_dir, "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8")
    if a.fake_link:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
        from fakelink import FakeHelper
        FakeHelper(cfg.data_dir, cfg.bank_db).start()
    if a.receipts:
        photo = (Path(__file__).resolve().parent.parent / "tests" / "data" / "receipt-synthetic.jpg").read_bytes()
        print(fixture.seed_receipts(srv.app.hub, cfg.bank_db, as_of, photo=photo), flush=True)
    print(f"dev server on http://127.0.0.1:{a.port} (synthetic, {root})", flush=True)
    srv.serve_forever()
    return 0


def seed_folders(hub) -> dict:
    def ok(method, path, body=None, q=None):
        st, out = hub.handle(method, path, q or {}, body)
        if st >= 300:
            raise SystemExit(f"folders demo: {method} {path} -> {st} {out}")
        return out
    txns = ok("GET", "/api/transactions", q={"limit": "2000"})["items"]
    hw = next(t for t in txns if t["merchant_key"] == "voltforge")
    refund = next(t for t in txns if t["merchant_key"] == "notewise" and t["amount_cents"] > 0)
    rule = ok("POST", "/api/rules", {"pattern": "promptly"})
    for b in ({"kind": "merchant", "ref": "promptly"}, {"kind": "txn", "ref": hw["id"]}, {"kind": "txn", "ref": refund["id"], "mode": "out"},
              {"kind": "rule", "ref": str(rule["id"])}):
        ok("POST", "/api/feedback", {"target": "folder", "action": "add", "slug": "ai", **b})
    return {"folders_demo": "ai", "members": 5}


def seed_statements(hub, root: Path, as_of: date) -> dict:
    import hashlib
    import json
    from datetime import timedelta
    from moneyhub_oss import engine, statements

    def line(key, label, sdate, due=None, amount=None, prior=None):
        ref = hashlib.sha256(f"{key}|{sdate}".encode()).hexdigest()[:32]
        return {"v": 1, "ref_hash": ref, "biller_key": key, "label": label, "statement_date": sdate.isoformat(), "amount_cents": amount,
                "due_date": due.isoformat() if due else None, "period_end": None, "prior_paid_cents": prior,
                "amount_known": amount is not None}
    due = engine.next_due(21, as_of)
    prev = engine.next_due(21, due - timedelta(days=40))
    spool = root / "spool" / "bill-statements.jsonl"
    spool.parent.mkdir(mode=0o700, exist_ok=True)
    spool.write_text("".join(json.dumps(x) + "\n" for x in (
        line("sunshine-k3d8", "Sunshine electric", prev - timedelta(days=20), prev, 12988),
        line("sunshine-k3d8", "Sunshine electric", due - timedelta(days=20), due, 13412, prior=12988),
        line("citywater-p5r1", "City water", as_of - timedelta(days=3)),
        line("lakeside-m4k9", "Lakeside Gas", as_of - timedelta(days=2), as_of + timedelta(days=12), 4480))))
    os.chmod(spool, 0o600)
    counts = statements.import_file(hub.hub, spool)
    for label, key in (("Electricity Sunshine", "sunshine-k3d8"), ("Water city", "citywater-p5r1")):
        hub.hub.execute("UPDATE bills SET statement_key=? WHERE label=?", (key, label))
    hub._bump()
    return counts


if __name__ == "__main__":
    sys.exit(main())
