#!/usr/bin/env python3
import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path.cwd()
SEEDS = ["7", "1", "2", "42", "12345", "0", "-7", str(2**40 + 3), str(2**100 + 12345)]
DATES = [None, "2026-10-24", "2026-01-31", "2028-02-29", "2099-12-31", "2026-03-01", "20261024", "2026-W43-6"]
EDGE_DATES = ["0002-12-22", "0002-12-21", "0003-01-15", "9999-11-30", "9999-12-01", "9999-12-20", "9999-12-31",
              "2026-13-01", "nope", ""]
SEED_TEXT = ["+7", " 7 ", "1_0", "٧", "-١٢", "abc", "1__0", "_1", "", "1" * 4301, "0" * 4300 + "5"]


def not_fixture(p):
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE items(item_id TEXT)")
    c.execute("INSERT INTO items VALUES('item_real')")
    c.commit()
    c.close()


def no_items(p):
    c = sqlite3.connect(p)
    c.execute("CREATE TABLE other(x)")
    c.commit()
    c.close()


SETUPS = {
    "none": lambda p: None,
    "text": lambda p: p.write_text("hello\n"),
    "empty": lambda p: p.write_bytes(b""),
    "dir": lambda p: p.mkdir(),
    "not-fixture": not_fixture,
    "no-items": no_items,
    "fixture": lambda p: subprocess.run([sys.executable, "-m", "moneyhub_oss", "fixture", str(p), "--seed", "3"],
                                        cwd=ROOT, check=True, capture_output=True),
}


def cases():
    for seed in SEEDS:
        for d in DATES:
            yield "none", ["store.sqlite", "--seed", seed] + (["--as-of", d] if d else [])
    for d in EDGE_DATES:
        yield "none", ["store.sqlite", "--as-of", d]
    for s in SEED_TEXT:
        yield "none", ["store.sqlite", "--as-of", "2026-10-24", "--seed", s]
    for argv in (["store.sqlite", "--se=42", "--as=2026-10-24"], ["--seed", "-5", "store.sqlite", "--as-of", "2026-10-24"],
                 [], ["a.sqlite", "b.sqlite"], ["store.sqlite", "--bogus"], ["store.sqlite", "--seed"],
                 ["store.sqlite", "--as-of", "--seed", "3"], ["--", "-store.sqlite", "--as-of", "2026-10-24"],
                 ["-h"], ["store.sqlite", "--help"], ["./store.sqlite//", "--as-of", "2026-10-24"],
                 ["missing/dir/store.sqlite", "--as-of", "2026-10-24"]):
        yield "none", argv
    for setup in SETUPS:
        if setup != "none":
            yield setup, ["store.sqlite", "--as-of", "2026-10-24"]
            yield setup, ["./store.sqlite", "--as-of", "2026-10-24", "--seed", "9"]


def err_line(stderr):
    lines = [x for x in stderr.splitlines() if x.strip()]
    if not lines:
        return ""
    last = lines[-1]
    if "error: " in last:
        return last.split("error: ", 1)[1]
    if last.startswith(("ValueError", "OverflowError", "sqlite3.", "OSError", "FileNotFoundError")):
        return last.split(":", 1)[0]
    return last


def run(side, setup, argv, work):
    if work.exists():
        shutil.rmtree(work)
    work.mkdir()
    target = work / "store.sqlite"
    SETUPS[setup](target)
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    cmd = [sys.executable, "-m", "moneyhub_oss", "fixture"] if side == "py" else [BIN, "fixture"]
    p = subprocess.run(cmd + argv, cwd=work, env=env, capture_output=True, text=True)
    stores = sorted(x for x in work.rglob("*") if x.is_file() and x.suffix == ".sqlite")
    state = []
    for s in stores:
        dump = subprocess.run(["sqlite3", str(s), ".dump"], capture_output=True, text=True).stdout
        state.append((str(s.relative_to(work)), oct(s.stat().st_mode & 0o777), dump))
    return {"rc": p.returncode, "stdout": p.stdout, "err": err_line(p.stderr), "state": state}


def main():
    global BIN
    ap = argparse.ArgumentParser()
    target = os.environ.get("CARGO_TARGET_DIR", str(ROOT / "rust" / "target"))
    ap.add_argument("--bin", default=str(Path(target) / "release" / "moneyhub-workers"))
    BIN = ap.parse_args().bin
    tmp = Path(tempfile.mkdtemp(prefix="fixture-parity-", dir=os.environ.get("REPLAY_TMP") or None))
    n = diffs = 0
    for setup, argv in cases():
        n += 1
        a = run("py", setup, argv, tmp / "w")
        b = run("rs", setup, argv, tmp / "w")
        if a != b:
            diffs += 1
            print(f"DIFF setup={setup} argv={argv!r}")
            for k in a:
                if a[k] != b[k]:
                    print(f"  {k}: py={str(a[k])[:300]!r}\n  {k}: rs={str(b[k])[:300]!r}")
    shutil.rmtree(tmp)
    print(f"fixture parity: {n} cases, {diffs} diffs")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
