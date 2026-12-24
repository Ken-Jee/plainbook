from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from moneyhub_oss import hubdb, trials
from tests.test_api import AS_OF, ServerCase

ROOT = Path(__file__).resolve().parent.parent


def series(key, first, kind="subscription", cadence="monthly", cents=1499, active=True):
    return {"merchant_key": key, "merchant": key.title(), "first_seen": first, "kind": kind, "cadence": cadence, "typical_cents": cents,
            "active": active, "occurrences": 4, "category": "subscriptions.media.streaming"}


def tx(key, day, cents):
    return {"merchant_key": key, "date": day, "amount_cents": cents}


def trow(i=1, ends="2030-06-20", ts="confirmed", st="confirmed", amt=1499, label="Streamly+"):
    return {"id": i, "label": label, "state": st, "active": 1, "trial_state": ts, "trial_ends_on": ends, "amount_cents": amt, "cadence": "monthly"}


class Suggest(unittest.TestCase):
    def test_bank_series_after_a_zero_check_or_an_absent_period(self):
        txns = [tx("old", "2029-06-01", -500), tx("zed", "2030-02-20", 0), tx("zed", "2030-03-01", -1499)]
        rec = [series("zed", "2030-03-01"),
               series("newbox", "2030-02-01"),
               series("ancient", "2029-06-15"),
               series("tinyco.example/bill", "2030-02-01"),
               series("billco", "2030-02-01", kind="bill"),
               series("gone", "2030-02-01", active=False)]
        rows = trials.from_series(txns, rec, AS_OF)
        self.assertEqual(sorted(r["match_key"] for r in rows), ["newbox", "tinyco.example/bill", "zed"])
        self.assertIn("$0.00 charge", next(r for r in rows if r["match_key"] == "zed")["basis"])
        self.assertEqual(trials.from_series([], rec, AS_OF), [])


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = hubdb.open_hub(Path(self.tmp.name) / "hub.sqlite")
        s = "2030-06-01T00:00:00+00:00"
        for label, state in (("Tunebox", "suggested"), ("Kept Plan", "confirmed"), ("No Thanks", "declined")):
            self.conn.execute("INSERT INTO bills(label, amount_cents, created_at, updated_at, kind, cadence, next_date, state) VALUES(?,?,?,?,?,?,?,?)",
                              (label, 999, s, s, "subscription", "monthly", "2030-07-01", state))

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_adds_once_attaches_to_a_suggested_sub_and_leaves_your_rows_alone(self):
        mk = lambda label, key=None: trials._row(label, 1299, "monthly", date(2030, 3, 3), AS_OF, "basis", key, "subscriptions.media.streaming")
        rows = [mk("Streamly+"), mk("tune box"), mk("Kept Plan"), mk("No Thanks"), mk("Zed", "zed")]
        c = trials.store(self.conn, rows, hubdb.now(), {"subscriptions.media.streaming"})
        self.assertEqual((c["added"], c["attached"], c["skipped"], c["converted"]), (2, 1, 2, 5))
        r = dict(self.conn.execute("SELECT * FROM bills WHERE label='Streamly+'").fetchone())
        self.assertEqual((r["state"], r["trial_state"], r["trial_ends_on"], r["category"], r["source"]), ("suggested", "suggested", "2030-03-03", "subscriptions.media.streaming", "suggested"))
        t = dict(self.conn.execute("SELECT * FROM bills WHERE label='Tunebox'").fetchone())
        self.assertEqual((t["state"], t["trial_state"]), ("suggested", "suggested"))
        self.assertIsNone(self.conn.execute("SELECT trial_state FROM bills WHERE label='Kept Plan'").fetchone()[0])
        again = trials.store(self.conn, rows, hubdb.now(), {"subscriptions.media.streaming"})
        self.assertEqual((again["added"], again["attached"]), (0, 0))
        trials.store(self.conn, [trials._row("Odd", 100, "monthly", date(2030, 3, 3), AS_OF, "b", None, "food.x")], hubdb.now(), {"subscriptions.other"})
        self.assertEqual(self.conn.execute("SELECT category FROM bills WHERE label='Odd'").fetchone()[0], "subscriptions.other")


class Banner(unittest.TestCase):
    def test_phases(self):
        today = date(2030, 6, 15)
        self.assertIsNone(trials.phase(trow(ends="2030-06-23"), today))
        self.assertEqual(trials.phase(trow(ends="2030-06-22"), today), "upcoming")
        self.assertEqual(trials.phase(trow(ends="2030-06-16"), today), "upcoming")
        self.assertEqual(trials.phase(trow(ends="2030-06-15"), today), "converted")
        self.assertEqual(trials.phase(trow(ends="2030-04-03"), today), "converted")
        for r in (trow(ts="cancelled"), trow(ts="converted"), trow(ts="suggested", st="suggested"), trow(st="declined"), trow(ends=None), trow(ends="junk"),
                  {**trow(), "active": 0}):
            self.assertIsNone(trials.phase(r, today), r)

    def test_words_and_order(self):
        today = date(2030, 6, 15)
        v = trials.view(trow(ends="2030-06-20"), today)
        self.assertEqual((v["eyebrow"], v["line"], v["note"], v["days_left"]), ("FREE TRIAL ENDS THU, JUN 20", "Streamly+ will charge $14.99", "Free trial ends Thu, Jun 20", 5))
        self.assertEqual(v["actions"], ["cancelled", "keep"])
        c = trials.view(trow(ends="2030-04-03"), today)
        self.assertEqual((c["eyebrow"], c["line"]), ("FREE TRIAL ENDED WED, APR 3", "Streamly+ now charges $14.99"))
        self.assertEqual(trials.view(trow(amt=None), today)["line"], "Streamly+ starts charging")
        b = trials.banner([trow(1, "2030-06-20"), trow(2, "2030-04-03"), trow(3, "2030-07-30"), trow(4, "2030-06-17")], today)
        self.assertEqual([x["id"] for x in b], [2, 4, 1])

    def test_cancel_end(self):
        self.assertEqual(trials.cancel_end(trow(ends="2030-06-20"), date(2030, 6, 15)), "2030-06-19")
        self.assertEqual(trials.cancel_end(trow(ends="2030-04-03"), date(2030, 6, 15)), "2030-06-15")


class Push(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.sent = []

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, ev):
        self.sent.append(ev)
        return True

    def at(self, day, hour=9):
        return datetime.fromisoformat(f"{day}T{hour:02d}:30")

    def test_once_per_trial_per_reminder(self):
        rows = [trow(1, "2030-06-22"), trow(2, "2030-06-22", ts="cancelled"), trow(3, "2030-06-22", st="suggested", ts="suggested")]
        self.assertEqual(trials.run(rows, self.dir, self.at("2030-06-14"), self.send)["due"], 0)
        r = trials.run(rows, self.dir, self.at("2030-06-15"), self.send)
        self.assertEqual((r["due"], r["sent"], r["trials"]), (1, 1, 1))
        self.assertEqual(trials.run(rows, self.dir, self.at("2030-06-15", 18), self.send)["due"], 0)
        self.assertEqual(trials.run(rows, self.dir, self.at("2030-06-18"), self.send)["due"], 0)
        r = trials.run(rows, self.dir, self.at("2030-06-21"), self.send)
        self.assertEqual(r["sent"], 1)
        self.assertEqual(trials.run(rows, self.dir, self.at("2030-06-22"), self.send)["due"], 0)
        self.assertEqual([e["reminder"] for e in self.sent], ["7d", "1d"])
        self.assertEqual(self.sent[1]["title"], "Free trial ends tomorrow")
        self.assertEqual(self.sent[0]["title"], "Free trial ends Sat, Jun 22")
        for e in self.sent:
            self.assertNotIn("$", e["title"] + e["body"])
            self.assertNotIn("14.99", e["body"])
            self.assertIn("Streamly+", e["body"])
        f = self.dir / trials.STATE_FILE
        self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
        self.assertNotIn("Streamly", f.read_text())
        self.sent.clear()
        moved = [trow(1, "2030-06-30")]
        r = trials.run(moved, self.dir, self.at("2030-06-29"), self.send)
        self.assertEqual((r["sent"], [e["reminder"] for e in self.sent]), (1, ["1d"]))

    def test_quiet_hours_failures_and_dry_run(self):
        rows = [trow(1, "2030-06-20")]
        r = trials.run(rows, self.dir, self.at("2030-06-15", 23), self.send)
        self.assertEqual((r["quiet"], r["sent"], self.sent), (True, 0, []))
        r = trials.run(rows, self.dir, self.at("2030-06-15", 6), self.send)
        self.assertTrue(r["quiet"])
        r = trials.run(rows, self.dir, self.at("2030-06-15"), self.send, dry_run=True)
        self.assertEqual((r["due"], r["sent"], self.sent), (1, 0, []))
        self.assertFalse((self.dir / trials.STATE_FILE).exists())
        r = trials.run(rows, self.dir, self.at("2030-06-15"), lambda ev: False)
        self.assertEqual((r["sent"], r["failed"]), (0, 1))
        self.assertEqual(trials.run(rows, self.dir, self.at("2030-06-15"), self.send)["sent"], 1)
        def broken(ev):
            raise OSError("no network")
        with self.assertRaises(OSError):
            trials.run([trow(2, "2030-06-20")], self.dir, self.at("2030-06-15"), broken)
        self.assertEqual(trials.run([trow(2, "2030-06-20")], self.dir, self.at("2030-06-15"), self.send)["sent"], 1)
        (self.dir / trials.STATE_FILE).write_text("junk")
        self.assertEqual(trials.read_state(self.dir / trials.STATE_FILE), {"sent": {}})

    def test_the_notifier_sender_passes_title_body_and_link_and_reports_delivery(self):
        class Fake:
            name = "fake"

            def __init__(self, ok):
                self.ok, self.calls = ok, []

            def send(self, title, body, url=None, **opts):
                self.calls.append((title, body, url))
                return self.ok
        ev = trials.due([trow(1, "2030-06-16")], date(2030, 6, 15), {})[0]
        good, bad = Fake(True), Fake(False)
        self.assertTrue(trials.notifier_sender(good, "https://example.invalid/#/recurring")(ev))
        self.assertFalse(trials.notifier_sender(bad, None)(ev))
        self.assertEqual(good.calls, [(ev["title"], ev["body"], "https://example.invalid/#/recurring")])
        self.assertEqual(bad.calls[0][2], None)


class TrialApi(ServerCase):
    def bank_same(self):
        self.assertEqual(self.money_db.read_bytes(), self.money_sha, "money store changed")

    def add(self, **kw):
        body = {"label": "Streamly+", "amount_cents": 1499, "kind": "subscription", "cadence": "monthly", **kw}
        st, b, _ = self.req("POST", "/api/bills", body)
        self.assertEqual(st, 201, b)
        return b

    def test_toggle_banner_actions_and_undo(self):
        st, b, _ = self.req("POST", "/api/bills", {"label": "Nodate", "kind": "subscription", "trial": True})
        self.assertEqual((st, b["error"]), (400, "a free trial needs the day it ends"))
        self.assertEqual(self.req("POST", "/api/bills", {"label": "X", "trial": "yes", "trial_ends_on": "2030-06-20"})[0], 400)
        self.assertEqual(self.req("POST", "/api/bills", {"label": "X", "trial": True, "trial_ends_on": "2030-02-31"})[0], 400)
        b = self.add(trial=True, trial_ends_on="2030-06-20")
        self.assertEqual((b["trial_state"], b["trial_ends_on"], b["next_date"], b["state"]), ("confirmed", "2030-06-20", "2030-06-20", "confirmed"))
        far = self.add(label="Laterbox", trial=True, trial_ends_on="2030-08-01")
        st, t, _ = self.req("GET", "/api/trials")
        self.assertEqual(st, 200)
        self.assertEqual([x["id"] for x in t["banner"]], [b["id"]])
        self.assertEqual(t["banner"][0]["eyebrow"], "FREE TRIAL ENDS THU, JUN 20")
        self.assertEqual({x["id"] for x in t["trials"]}, {b["id"], far["id"]})
        rec = self.req("GET", "/api/recurring")[1]
        self.assertEqual([x["id"] for x in rec["trial_banner"]], [b["id"]])
        k = next(x for x in rec["keyed"] if x["bill_id"] == b["id"])
        self.assertEqual(k["trial"]["note"], "Free trial ends Thu, Jun 20")
        self.assertEqual(k["next_expected"], "2030-06-20")
        self.assertEqual([x["id"] for x in self.req("GET", "/api/subscriptions")[1]["trial_banner"]], [b["id"]])
        self.bank_same()
        self.assertEqual(self.req("POST", f"/api/trials/{b['id']}", {"action": "nope"})[0], 400)
        st, r, _ = self.req("POST", f"/api/trials/{b['id']}", {"action": "cancelled"})
        self.assertEqual((st, r["trial_state"], r["ends_on"]), (200, "cancelled", "2030-06-19"))
        self.bank_same()
        self.assertEqual(self.req("GET", "/api/trials")[1]["banner"], [])
        k = next(x for x in self.req("GET", "/api/recurring")[1]["keyed"] if x["bill_id"] == b["id"])
        self.assertTrue(k["ended"])
        self.assertIsNone(k["trial"])
        self.assertEqual(self.req("POST", f"/api/trials/{b['id']}", {"action": "keep"})[0], 409)
        st, u, _ = self.req("POST", f"/api/trials/{b['id']}/undo")
        self.assertEqual((st, u["trial_state"], u["ends_on"]), (200, "confirmed", None))
        self.bank_same()
        self.assertEqual(self.req("POST", f"/api/trials/{b['id']}/undo")[0], 409)
        self.assertEqual([x["id"] for x in self.req("GET", "/api/trials")[1]["banner"]], [b["id"]])
        st, r, _ = self.req("POST", f"/api/trials/{b['id']}", {"action": "keep"})
        self.assertEqual((st, r["trial_state"]), (200, "converted"))
        self.assertEqual(self.req("GET", "/api/trials")[1]["banner"], [])
        self.assertFalse(next(x for x in self.req("GET", "/api/recurring")[1]["keyed"] if x["bill_id"] == b["id"])["ended"])
        self.assertEqual(self.req("POST", "/api/trials/999999", {"action": "keep"})[0], 404)
        st, p, _ = self.req("PATCH", f"/api/bills/{far['id']}", {"trial": False})
        self.assertEqual((st, p["trial_state"], p["trial_ends_on"]), (200, None, None))
        self.bank_same()

    def test_suggested_trial_on_the_confirm_card(self):
        conn = self.srv.app.hub.hub
        rows = [trials._row("Applebox TV", 999, "monthly", date(2030, 3, 3), AS_OF, "Apple's purchase list ...", None, None)]
        with self.srv.app.hub.lock:
            trials.store(conn, rows, hubdb.now(), None)
        self.srv.app.hub._bump()
        sid = conn.execute("SELECT id FROM bills WHERE label='Applebox TV'").fetchone()[0]
        self.assertEqual(self.req("GET", "/api/trials")[1]["banner"], [])
        sug = next(s for s in self.req("GET", "/api/recurring")[1]["suggested"] if s["id"] == sid)
        self.assertEqual((sug["trial"], sug["trial_ends_on"], sug["trial_converted"]), (True, "2030-03-03", True))
        self.assertEqual(self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": True, "trial_ends_on": "2030-3-3"}]})[0], 400)
        st, r, _ = self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": True, "trial_ends_on": "2030-03-04"}]})
        self.assertEqual((st, r["confirmed"], r["trials"]), (200, 1, 1))
        self.bank_same()
        ban = self.req("GET", "/api/trials")[1]["banner"]
        self.assertEqual([(x["id"], x["phase"], x["trial_ends_on"]) for x in ban], [(sid, "converted", "2030-03-04")])
        st, r2, _ = self.req("POST", "/api/subscriptions/confirm", {"items": [{**r["before"][0], "state": r["before"][0]["state"]}]})
        self.assertEqual(st, 200)
        row = dict(conn.execute("SELECT state, trial_state, trial_ends_on FROM bills WHERE id=?", (sid,)).fetchone())
        self.assertEqual(row, {"state": "suggested", "trial_state": "suggested", "trial_ends_on": "2030-03-03"})
        self.assertEqual(self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "state": "suggested", "trial_state": "maybe"}]})[0], 400)
        self.assertEqual(self.req("POST", f"/api/trials/{sid}", {"action": "keep"})[0], 409)
        self.req("POST", "/api/subscriptions/confirm", {"items": [{"id": sid, "ok": False}]})
        self.assertEqual(self.req("GET", "/api/trials")[1]["banner"], [])
        self.bank_same()


def check_background_notice(command: list[str]) -> None:
    """The jobs the installer starts tell a phone a week before a free trial ends. Used for both programs.

    The phone's key is broken, so nothing leaves the computer: each try to reach it is counted on its row."""
    from moneyhub_oss import fixture
    with tempfile.TemporaryDirectory() as tmp:
        root, now = Path(tmp), datetime.now(timezone.utc)
        ahead = now.hour - 12
        today = (now - timedelta(hours=ahead)).date()  # noon in this time zone, so quiet hours never hold the notice
        fixture.build(root / "money.sqlite", today)
        env = {k: v for k, v in os.environ.items() if not k.startswith("MONEYHUB_")}
        env.update(MONEYHUB_DATA_DIR=str(root / "hub"), MONEYHUB_BANK_DB=str(root / "money.sqlite"), MONEYHUB_NOTIFIER="webpush", TZ=f"XXX{ahead:+d}")
        (root / "hub").mkdir(mode=0o700)

        def run(check: bool = True) -> dict:
            p = subprocess.run([*command, "schedule", "--once", "--jobs", "push"], env=env, cwd=ROOT, check=check, capture_output=True, text=True, timeout=120)
            return json.loads(p.stdout.partition("push: ")[2].splitlines()[0])

        def tries(ends_in: int, prefs: str = "{}", check: bool = True) -> int:
            (root / "hub" / "schedule.json").unlink(missing_ok=True)
            with contextlib.closing(sqlite3.connect(root / "hub" / "hub.sqlite")) as c:
                c.execute("DELETE FROM push_subscriptions")
                c.execute("INSERT INTO push_subscriptions(endpoint, p256dh, auth, vapid_pub, created_at) VALUES('https://web.push.apple.com/x', 'BAAA', 'x', 'x', 'x')")
                c.execute("DELETE FROM bills")
                ends = (today + timedelta(days=ends_in)).isoformat()
                c.execute("INSERT INTO bills(label, due_day, amount_cents, variable, source, created_at, updated_at, kind, cadence, next_date, state, "
                          "confirmed_at, trial_state, trial_ends_on) VALUES('Streamly+', 21, 999, 0, 'manual', 'x', 'x', 'subscription', 'monthly', ?, "
                          "'confirmed', 'x', 'confirmed', ?)", (ends, ends))
                c.execute("INSERT OR REPLACE INTO settings(key, value) VALUES('push.prefs', ?)", (prefs,))
                c.commit()
            told.append(run(check))
            with contextlib.closing(sqlite3.connect(root / "hub" / "hub.sqlite")) as c:
                return c.execute("SELECT failures FROM push_subscriptions").fetchone()[0]
        told: list[dict] = []
        run()  # makes the app's store
        got = [tries(7), tries(5), tries(8), tries(1), tries(5, '{"bill": false}')]
        assert got == [1, 1, 0, 0, 0], ("7 and 5 days before; not 8; not the day before, which the evening reminder covers; not with bill reminders off", got)
        assert [r["failed"] for r in told] == [1, 1, 0, 0, 0], ("a notice that did not arrive is a failed one", told)
        (root / "hub" / "trial-push.json.tmp").mkdir()  # the record cannot be written, as on a full disk
        assert (tries(7, check=False), told[-1]["state"]) == (0, "failed"), ("no notice without a record: it would come again every 5 minutes", told[-1])


class Cli(unittest.TestCase):
    def test_the_installed_jobs_tell_a_phone_a_week_before_a_trial_ends(self):
        check_background_notice([sys.executable, "-m", "moneyhub_oss"])

    def test_the_weeks_notice_goes_once_and_hides_the_name_when_asked(self):
        from types import SimpleNamespace
        from unittest import mock
        for prefs, title in (("{}", "Streamly+: the free trial ends Fri, Jun 21."), ('{"names": false}', "A subscription: the free trial ends Fri, Jun 21.")):
            with tempfile.TemporaryDirectory() as tmp, contextlib.closing(hubdb.open_hub(Path(tmp) / "hub.sqlite")) as c:
                c.execute("INSERT INTO bills(label, due_day, amount_cents, variable, source, created_at, updated_at, kind, cadence, next_date, state, "
                          "confirmed_at, trial_state, trial_ends_on) VALUES('Streamly+', 21, 999, 0, 'manual', 'x', 'x', 'subscription', 'monthly', "
                          "'2030-06-21', 'confirmed', 'x', 'confirmed', '2030-06-21')")
                hubdb.set_setting(c, "push.prefs", prefs)
                sent = []
                phone = SimpleNamespace(name="fake", send=lambda title, body, url=None: sent.append(body) or True)
                with mock.patch("moneyhub_oss.notifier.from_config", return_value=phone):
                    got = [trials.week_before(SimpleNamespace(data_dir=Path(tmp)), c, datetime(2030, 6, d, h)) for d, h in ((13, 9), (14, 6), (14, 9), (14, 10), (20, 9))]
                self.assertEqual([r.get("sent", 0) for r in got], [0, 0, 1, 0, 0])
                self.assertTrue(sent[0].startswith(title), sent)

    def test_suggest_and_reminder_cli_counts_only_and_never_write_the_bank(self):
        from unittest import mock
        from moneyhub_oss import cli, fixture
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.build(root / "money.sqlite", AS_OF)
            (root / "hub").mkdir(mode=0o700)
            env = {**os.environ, "MONEYHUB_DATA_DIR": str(root / "hub"), "MONEYHUB_BANK_DB": str(root / "money.sqlite"),
                   "MONEYHUB_TODAY": AS_OF.isoformat(), "MONEYHUB_NOTIFIER": "none"}
            run = lambda *a: subprocess.run([sys.executable, "-m", "moneyhub_oss", *a], env=env, capture_output=True, text=True, timeout=120, cwd=ROOT)
            bank = (root / "money.sqlite").read_bytes()
            p = run("trials-suggest", "--dry-run")
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertRegex(p.stdout, r"^proposed=\d+ converted=\d+\n$")
            p = run("trials-suggest")
            self.assertRegex(p.stdout, r"added=\d+")
            c = sqlite3.connect(root / "hub" / "hub.sqlite")
            c.execute("INSERT INTO bills(label, due_day, amount_cents, variable, source, created_at, updated_at, kind, cadence, next_date, state, "
                      "confirmed_at, trial_state, trial_ends_on) VALUES('Streamly+', 21, 999, 0, 'manual', 'x', 'x', 'subscription', 'monthly', "
                      "'2030-06-21', 'confirmed', 'x', 'confirmed', '2030-06-21')")
            c.commit()
            c.close()
            p = run("trial-push", "--dry-run", "--now", "2030-06-15T09:30")
            self.assertEqual(json.loads(p.stdout.split(" ", 1)[1]), {"trials": 1, "due": 1, "sent": 0, "failed": 0, "quiet": False, "dry_run": True,
                                                                      "notifier": "none"})
            self.assertFalse((root / "hub" / trials.STATE_FILE).exists())
            sent = []

            class Fake:
                name = "fake"

                def send(self, title, body, url=None, **opts):
                    sent.append((title, body))
                    return True
            out = io.StringIO()
            with mock.patch.dict(os.environ, {k: env[k] for k in env if k.startswith("MONEYHUB_")}), \
                    mock.patch("moneyhub_oss.notifier.from_config", return_value=Fake()), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["trial-push", "--now", "2030-06-15T09:30"]), 0)
            self.assertEqual(json.loads(out.getvalue().split(" ", 1)[1])["sent"], 1)
            self.assertEqual(len(sent), 1)
            self.assertNotIn("Streamly", out.getvalue())
            self.assertEqual(stat.S_IMODE((root / "hub" / trials.STATE_FILE).stat().st_mode), 0o600)
            self.assertEqual((root / "money.sqlite").read_bytes(), bank)


if __name__ == "__main__":
    unittest.main()
