from __future__ import annotations

import contextlib
import fcntl
import os
from pathlib import Path

LOCK = "heavy.lock"


@contextlib.contextmanager
def hold(data_dir: Path, blocking: bool = True):
    fd = os.open(Path(data_dir) / LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)
