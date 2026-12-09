"""Tests never see the real home folder: a machine running Plainbook has a bank key, a helper.json and saved
state under ~/.config/plainbook, and those must not change what a test sees."""
import atexit
import os
import shutil
import tempfile
from pathlib import Path

_real = Path.home()
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_real / ".cache" / "ms-playwright"))
_home = tempfile.mkdtemp(prefix="plainbook-test-home-")
os.environ["HOME"] = _home
atexit.register(shutil.rmtree, _home, True)
