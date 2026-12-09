"""`plainbook demo` from the one-line installer's command: a separate demo that never touches the install.

The command is the one install.sh writes, run against a stand-in program that records what it was given.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def wrapper_text(prog: Path, conf: Path) -> str:
    """The plainbook command as install.sh's write_command writes it."""
    body = re.search(r"\n    cat <<'EOF'\n(.*?)\nEOF\n", (ROOT / "install.sh").read_text(), re.S)[1]
    return f"#!/bin/sh\npb__prog='{prog}'\npb__conf='{conf}'\npb__port=8151\n{body}\n"


FAKE = """#!/bin/sh
out='{out}'
env > "$out/env"
echo "$@" > "$out/args"
mkdir -p "$MONEYHUB_DATA_DIR/demo" && : > "$MONEYHUB_DATA_DIR/demo/hub.sqlite" && chmod 400 "$MONEYHUB_DATA_DIR/demo/hub.sqlite"
trap 'echo stopped > "$out/stopped"; exit 0' TERM INT
echo $$ > "$out/pid"
while :; do sleep 0.05; done
"""


class Demo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="pb-demo-test-")
        root = Path(self.tmp.name)
        self.prog, self.conf, self.out = root / "prog", root / "conf", root / "out"
        for d in (self.prog / "bin", self.prog / "data", self.conf, self.out, root / "tmp"):
            d.mkdir(parents=True)
        (self.conf / "plainbook.env").write_text("MONEYHUB_PASSWORD=synthetic-owner-password\nMONEYHUB_NOTIFIER=ntfy\n")
        fake = self.prog / "bin" / "plainbook"
        fake.write_text(FAKE.format(out=self.out))
        fake.chmod(0o755)
        self.cmd = root / "plainbook"
        self.cmd.write_text(wrapper_text(self.prog, self.conf))
        self.cmd.chmod(0o755)
        self.env = {"PATH": os.environ["PATH"], "HOME": str(root), "TMPDIR": str(root / "tmp"), "LANG": "C.UTF-8"}

    def tearDown(self):
        self.tmp.cleanup()

    def start(self, *args):
        # Like a terminal: its own process group, with Ctrl-C (SIGINT) not ignored.
        proc = subprocess.Popen([str(self.cmd), "demo", *args], env=self.env, start_new_session=True,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(proc.stdout.close)
        for _ in range(200):
            if (self.out / "pid").exists():
                return proc
            if proc.poll() is not None:
                self.fail(f"the demo stopped: {proc.stdout.read()}")
            time.sleep(0.05)
        proc.kill()
        self.fail("the demo did not start")

    def recorded_env(self) -> dict:
        return dict(line.split("=", 1) for line in (self.out / "env").read_text().splitlines() if "=" in line)

    def stop_like_ctrl_c(self, proc) -> int:
        os.killpg(proc.pid, signal.SIGINT)  # what a terminal does: the whole foreground group gets it
        return proc.wait(timeout=20)

    def test_ctrl_c_stops_the_demo_and_deletes_its_folder(self):
        proc = self.start()
        env = self.recorded_env()
        folder = Path(env["MONEYHUB_DATA_DIR"])
        self.assertTrue((folder / "demo" / "hub.sqlite").exists())
        self.assertEqual(self.stop_like_ctrl_c(proc), 130)
        self.assertEqual((self.out / "stopped").read_text().strip(), "stopped")
        self.assertFalse(folder.exists(), "the demo's folder is deleted, read-only files too")
        pid = int((self.out / "pid").read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertIn("Your own Plainbook and its data are not touched", proc.stdout.read())

    def test_it_runs_apart_from_the_install(self):
        proc = self.start()
        env = self.recorded_env()
        self.stop_like_ctrl_c(proc)
        self.assertEqual((self.out / "args").read_text().strip(), "demo")
        self.assertEqual((env["MONEYHUB_PORT"], env["MONEYHUB_BIND"]), ("8152", "127.0.0.1"))
        folder = env["MONEYHUB_DATA_DIR"]
        self.assertTrue(folder.startswith(self.env["TMPDIR"] + "/plainbook-demo."), folder)
        self.assertEqual(env["HOME"], folder, "no bank key, sync helper or settings from the real home")
        self.assertNotIn("MONEYHUB_PASSWORD", env, "none of the install's settings")
        self.assertNotIn("MONEYHUB_NOTIFIER", env)
        self.assertEqual(sorted(k for k in env if k.startswith("MONEYHUB_")),
                         ["MONEYHUB_BIND", "MONEYHUB_DATA_DIR", "MONEYHUB_PORT"])
        self.assertEqual(list((self.prog / "data").iterdir()), [], "the real data folder is untouched")

    def test_it_moves_off_8152_when_the_app_itself_uses_it_and_takes_a_port_given(self):
        (self.conf / "plainbook.env").write_text("export MONEYHUB_PORT='8152'\n")
        proc = self.start()
        self.assertEqual(self.recorded_env()["MONEYHUB_PORT"], "8153")
        self.stop_like_ctrl_c(proc)
        (self.out / "pid").unlink()
        proc = self.start("--port", "8160")
        self.assertEqual((self.out / "args").read_text().strip(), "demo --port 8160")
        self.stop_like_ctrl_c(proc)

    def test_terminate_stops_it_too(self):
        proc = self.start()
        folder = Path(self.recorded_env()["MONEYHUB_DATA_DIR"])
        proc.terminate()
        self.assertEqual(proc.wait(timeout=20), 143)
        self.assertFalse(folder.exists())
        self.assertTrue((self.out / "stopped").exists())


@unittest.skipUnless(os.environ.get("MONEYHUB_TEST_NATIVE_BIN"), "set MONEYHUB_TEST_NATIVE_BIN to the Rust program")
class RealProgram(Demo):
    """The same command with the real program: it serves made-up data, and Ctrl-C stops it and deletes its folder."""

    def setUp(self):
        super().setUp()
        fake = self.prog / "bin" / "plainbook"
        fake.unlink()
        fake.symlink_to(Path(os.environ["MONEYHUB_TEST_NATIVE_BIN"]).resolve())

    def test_ctrl_c_stops_the_demo_and_deletes_its_folder(self):
        import json
        import socket
        import urllib.request
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        proc = subprocess.Popen([str(self.cmd), "demo", "--port", str(port)], env=self.env, start_new_session=True,
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(proc.stdout.close)
        login = None
        for _ in range(600):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/login", timeout=2) as reply:
                    login = json.load(reply)
                break
            except OSError:
                if proc.poll() is not None:
                    self.fail(proc.stdout.read())
                time.sleep(0.1)
        self.assertEqual(login["auth"], "pin", "the demo's PIN, not the install's password")
        folders = list(Path(self.env["TMPDIR"]).glob("plainbook-demo.*"))
        self.assertEqual(len(folders), 1)
        self.assertTrue((folders[0] / "demo" / "hub.sqlite").exists())
        self.assertEqual(self.stop_like_ctrl_c(proc), 130)
        self.assertFalse(folders[0].exists())
        with self.assertRaises(OSError):
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2)
        self.assertEqual(list((self.prog / "data").iterdir()), [])

    test_it_runs_apart_from_the_install = test_it_moves_off_8152_when_the_app_itself_uses_it_and_takes_a_port_given = None
    test_terminate_stops_it_too = None


if __name__ == "__main__":
    unittest.main()
