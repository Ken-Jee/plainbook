from __future__ import annotations

import argparse
import io
import json
import os
import signal
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from moneyhub_oss import scheduler

T0 = 1_800_000_000.0


class Jobs(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name) / "hub"
        self.calls: list[str] = []

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, name: str, every: float = 60.0, result: dict | None = None, boom: Exception | None = None):
        def run() -> dict:
            self.calls.append(name)
            if boom:
                raise boom
            return result or {}
        return scheduler.Job(name, every, run)

    def state(self) -> dict:
        return json.loads((self.data / scheduler.STATE).read_text())

    def test_the_first_tick_runs_everything_then_waits_for_the_interval(self):
        jobs = [self.job("a"), self.job("b", 600)]
        first = scheduler.run_due(jobs, self.data, now=T0)
        self.assertEqual([r["state"] for r in first.values()], ["ok", "ok"])
        self.assertEqual(self.calls, ["a", "b"])
        second = scheduler.run_due(jobs, self.data, now=T0 + 59)
        self.assertEqual([r["state"] for r in second.values()], ["wait", "wait"])
        self.assertEqual(self.calls, ["a", "b"], "a job that is not due is not called")
        third = scheduler.run_due(jobs, self.data, now=T0 + 60)
        self.assertEqual([r["state"] for r in third.values()], ["ok", "wait"])
        self.assertEqual(self.calls, ["a", "b", "a"])

    def test_the_state_file_is_private_and_records_each_job(self):
        scheduler.run_due([self.job("a", result={"n": 3})], self.data, now=T0)
        st = self.data / scheduler.STATE
        self.assertEqual(stat.S_IMODE(st.stat().st_mode), 0o600)
        row = self.state()["jobs"]["a"]
        self.assertEqual(row["state"], "ok")
        self.assertEqual(row["error"], None)
        self.assertEqual(row["at"], "2027-01-15T08:00:00+00:00")

    def test_a_clock_that_goes_backwards_does_not_re_run_a_job(self):
        scheduler.run_due([self.job("a", 60)], self.data, now=T0)
        self.assertEqual(scheduler.run_due([self.job("a", 60)], self.data, now=T0 - 5)["a"]["state"], "wait")

    def test_one_broken_job_does_not_stop_the_others(self):
        jobs = [self.job("bad", boom=RuntimeError("no network")), self.job("good", result={"n": 1})]
        res = scheduler.run_due(jobs, self.data, now=T0)
        self.assertEqual(res["bad"]["state"], "failed")
        self.assertIn("RuntimeError: no network", res["bad"]["error"])
        self.assertEqual(res["good"]["state"], "ok")
        self.assertEqual(self.calls, ["bad", "good"])
        row = self.state()["jobs"]["bad"]
        self.assertEqual((row["state"], row["error"]), ("failed", "RuntimeError: no network"))
        later = scheduler.run_due(jobs, self.data, now=T0 + 61)
        self.assertEqual((later["bad"]["state"], later["good"]["state"]), ("failed", "ok"))

    def test_a_dry_run_runs_nothing_and_writes_nothing(self):
        res = scheduler.run_due([self.job("a")], self.data, now=T0, dry_run=True)
        self.assertEqual(res, {"a": {"state": "due"}})
        self.assertEqual(self.calls, [])
        self.assertFalse((self.data / scheduler.STATE).exists())

    def test_a_corrupt_state_file_starts_over(self):
        self.data.mkdir(parents=True)
        (self.data / scheduler.STATE).write_text("{not json")
        self.assertEqual(scheduler.run_due([self.job("a")], self.data, now=T0)["a"]["state"], "ok")
        (self.data / scheduler.STATE).write_text(json.dumps({"jobs": "nope"}))
        self.assertEqual(scheduler.run_due([self.job("a")], self.data, now=T0)["a"]["state"], "ok")
        self.assertEqual(len(self.calls), 2)

    def test_the_loop_keeps_ticking_until_it_is_stopped(self):
        logged: list[str] = []
        ticks: list[float] = []

        def sleep(sec: float) -> None:
            ticks.append(sec)
            if len(ticks) > 1:
                raise SystemExit(0)

        before = signal.getsignal(signal.SIGTERM)
        try:
            with self.assertRaises(SystemExit):
                scheduler.loop([self.job("ping")], self.data, tick=5, log=logged.append, sleep=sleep)
        finally:
            signal.signal(signal.SIGTERM, before)
        self.assertEqual(ticks, [5, 5])
        self.assertEqual(self.calls, ["ping"])
        self.assertEqual(logged, ["scheduler: ping ok"])


class Wiring(unittest.TestCase):
    def test_only_the_jobs_that_can_run_are_scheduled(self):
        from moneyhub_oss.cli import _sched_jobs
        from moneyhub_oss.config import Config
        with tempfile.TemporaryDirectory() as d:
            quiet = Config(data_dir=Path(d), pin=None, no_auth=True, receipts=False)
            self.assertEqual(_sched_jobs(quiet, ["sync", "receipts"]), [], "nothing to run without a source")
            with self.assertRaises(ValueError):
                _sched_jobs(quiet, ["nope"])
            push = _sched_jobs(quiet, ["push"], every=90)
            self.assertEqual([(j.name, j.every) for j in push], [("push", 90)])
            busy = Config(data_dir=Path(d), pin=None, no_auth=True, bank_source="demo", receipts=True)
            self.assertEqual([j.name for j in _sched_jobs(busy, ["sync", "push", "receipts"])],
                             ["sync", "push", "receipts"])

    def test_the_nightly_backup_job_is_registered(self):
        from moneyhub_oss.cli import _sched_jobs
        from moneyhub_oss.config import Config
        with tempfile.TemporaryDirectory() as d:
            cfg = Config(data_dir=Path(d), pin=None, no_auth=True)
            self.assertEqual([(j.name, j.every) for j in _sched_jobs(cfg, ["backup"])], [("backup", 86400)])

    def test_the_jobs_service_list_leaves_the_sync_to_the_sync_service(self):
        from moneyhub_oss.cli import _sched_jobs
        from moneyhub_oss.config import Config
        with tempfile.TemporaryDirectory() as d:
            busy = Config(data_dir=Path(d), pin=None, no_auth=True, bank_source="demo", receipts=True)
            self.assertEqual([j.name for j in _sched_jobs(busy, ["push", "receipts", "backup"])],
                             ["push", "receipts", "backup"])

    def test_a_run_with_nothing_to_do_exits_clean(self):
        from moneyhub_oss import cli
        from moneyhub_oss.config import Config
        with tempfile.TemporaryDirectory() as d:
            quiet = Config(data_dir=Path(d), pin=None, no_auth=True, receipts=False)
            a = argparse.Namespace(jobs="sync,receipts", once=True, dry_run=False, interval=None)
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(cli._schedule_cmd(quiet, a), 0)
            self.assertIn("nothing to schedule", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
