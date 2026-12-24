"""The installer's wait after an update, with the time and the services made up."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = (ROOT / "install.sh").read_text().rsplit('main "$@"', 1)[0] + "}\n"
# A second passes with each `sleep`. The program says it upgrades until second $busy, then answers.
STUBS = """
data=$PWD/data prog=$PWD/prog logs=$PWD/logs bindir=$PWD/bin cmd=$PWD/bin/plainbook mode=background t=0 services='app sync jobs'
mkdir -p "$data/backups" "$prog/run"
sleep() { t=$((t + 1)); }
pid_alive() { case $1 in */upgrading) [ $t -lt "$busy" ] ;; *) pid=7 ;; esac; }
running() { :; }
http_status() { if [ $t -ge "$busy" ] && [ -z "${broken:-}" ]; then echo 200; else echo 000; fi; }
"""


class Update(unittest.TestCase):
    def sh(self, script: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as d:
            return subprocess.run(["sh", "-c", SCRIPT + STUBS + script], cwd=d, capture_output=True, text=True, timeout=60)

    def test_it_waits_for_a_long_upgrade(self):
        got = self.sh("busy=400; wait_healthy 1 && echo started at $t")
        self.assertIn("started at 401", got.stdout, got.stderr)
        self.assertIn("This can take a few minutes", got.stdout)

    def test_it_gives_up_on_a_program_that_never_answers(self):
        got = self.sh("busy=0 broken=1; wait_healthy 1 || echo gave up at $t")
        self.assertIn("gave up at 60", got.stdout, got.stderr)

    def test_an_upgrade_without_end_is_not_waited_for_without_end(self):
        got = self.sh("busy=99999; wait_healthy 1 || echo gave up at $t; upgrading && echo still at it")
        self.assertIn("gave up at 900\nstill at it", got.stdout, got.stderr)

    def test_a_failed_update_says_what_to_do(self):
        got = self.sh("""
busy=0 phase=starting stage=$PWD/stage new_version=9.9.9 binary_hash=x
stop_services() { :; }
prior=$stage/previous; mkdir -p "$prior/bin"; echo old > "$prior/bin/moneyhub"
touch "$data/backups/moneyhub-before-v9.9.9-20300101T000000Z.tar.gz" "$data/backups/moneyhub-before-v1.0.0-20290101T000000Z.tar.gz"
(recover_install) && echo no error""")
        self.assertNotIn("no error", got.stdout)
        for words in ("it is stopped", "bin/plainbook start", "/logs", "moneyhub-before-v9.9.9-20300101T000000Z.tar.gz", "/stage/previous", "#go-back-to-the-older-version"):
            self.assertIn(words, got.stdout)
        self.assertNotIn("v1.0.0", got.stdout)


if __name__ == "__main__":
    unittest.main()
