import argparse
import json
from pathlib import Path
import subprocess
import sys


def run(reference, binary):
    sys.path.insert(0, str(reference))
    from moneyhub_oss import engine
    names = [(f"POS DEBIT 1234 {p.upper()} #55 CA", None) for p in engine._sort_table()[0]]
    names += [(f"Sq *{p} Pending +18005550100", None) for p in engine._sort_table()[0]]
    names += [("Pos Debit- 1234 1234 Zqxshop.com Zqxshop DE", None), ("ZQX DINE IN", None), ("McDonald's F1234", None), ("AT&T*BILL", None),
              ("Café Ünicode", None), ("ZQX", "Starbucks"), ("", ""), (None, None)]
    calls = [(fn, [n, m]) for n, m in names for fn in ("clean_merchant", "merchant_key")]
    calls += [("builtin_category", [n, m, inflow]) for n, m in names for inflow in (False, True)]
    lines = "".join(json.dumps({"fn": f"engine.{fn}", "args": args}) + "\n" for fn, args in calls)
    out = subprocess.run([str(binary)], input=lines, capture_output=True, text=True, timeout=60, check=True).stdout.splitlines()
    assert len(out) == len(calls), (len(out), len(calls))
    mismatches = []
    for (fn, args), line in zip(calls, out):
        got = json.loads(line)
        want = getattr(engine, fn)(*args)
        if "ok" not in got or got["ok"] != want:
            mismatches.append({"fn": fn, "args": args, "python": want, "rust": got})
    assert not mismatches, mismatches[:10]
    return {"cases": len(calls), "passed": len(calls)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--rust", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run(args.reference.resolve(), args.rust.resolve())
    args.out.write_text(json.dumps(result, indent=2) + "\n")
