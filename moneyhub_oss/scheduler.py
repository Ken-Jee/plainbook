from __future__ import annotations

import json
import os
import signal
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .backup import BUSY

STATE = "schedule.json"
TICK_S = 30.0


@dataclass(frozen=True)
class Job:
    name: str
    every: float
    run: Callable[[], dict]


def _load(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {"jobs": {}}
    if not isinstance(raw, dict) or not isinstance(raw.get("jobs"), dict):
        return {"jobs": {}}
    return raw


def _save(path: Path, state: dict) -> None:
    partial = path.with_name(path.name + ".part")
    fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(state, indent=1, sort_keys=True))
    os.replace(partial, path)


def _at(state: dict, name: str) -> float | None:
    raw = (state.get("jobs", {}).get(name) or {}).get("at")
    try:
        return datetime.fromisoformat(raw).timestamp() if raw else None
    except (TypeError, ValueError):
        return None


def _past(raw, now: float) -> str | None:
    """A saved time, unless it is from the future: that was saved while the clock was wrong."""
    try:
        return raw if raw and datetime.fromisoformat(raw).timestamp() <= now + 86400 else None
    except (TypeError, ValueError):
        return None


def due(job: Job, state: dict, now: float) -> bool:
    last = _at(state, job.name)
    every = job.every
    row = state.get("jobs", {}).get(job.name) or {}
    if job.name == "backup" and row.get("state") == "failed":
        # A backup that failed must not wait for tomorrow. One that met a running sync or import tries again in a minute.
        every = min(every, 60 if BUSY in (row.get("error") or "") else 3600)
    # A time far in the future comes from a clock that was wrong. Waiting for it could take years.
    return last is None or abs(now - last) >= every


def run_due(jobs: list[Job], data_dir: Path, *, now: float | None = None, dry_run: bool = False, state_file: str = STATE) -> dict:
    directory = Path(data_dir)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / state_file
    state = _load(path)
    stamp = time.time() if now is None else now
    out: dict[str, dict] = {}
    for job in jobs:
        if not due(job, state, stamp):
            out[job.name] = {"state": "wait"}
            continue
        if dry_run:
            out[job.name] = {"state": "due"}
            continue
        started = time.time()
        at = datetime.fromtimestamp(stamp, timezone.utc).replace(microsecond=0).isoformat()
        if job.name == "backup" and state["jobs"].get(job.name):
            # Saved before it runs: a worker that dies in the backup still tried it.
            state["jobs"][job.name]["started"] = at
            _save(path, state)
        try:
            out[job.name] = {"state": "ok", **(job.run() or {})}
        except Exception as e:
            out[job.name] = {"state": "failed", "error": f"{type(e).__name__}: {str(e)[:140]}"}
        out[job.name]["seconds"] = round(time.time() - started, 3)
        ok, last = out[job.name]["state"] == "ok", state["jobs"].get(job.name) or {}
        ok_at = at if ok else _past(last.get("ok_at"), stamp)
        # The first of the tries that failed since the last good one.
        since = None if ok else _past(last.get("since"), stamp) or (_past(last.get("at"), stamp) if last.get("state") == "failed" else None) or at
        state["jobs"][job.name] = {"at": at, "state": out[job.name]["state"], "error": out[job.name].get("error"), "ok_at": ok_at, "since": since}
        _save(path, state)
    return out


def loop(jobs: list[Job], data_dir: Path, *, tick: float = TICK_S, log: Callable[[str], None] = print,
         sleep: Callable[[float], None] = time.sleep) -> None:
    def stop(signum, _frame):
        raise SystemExit(128 + signum)
    signal.signal(signal.SIGTERM, stop)
    while True:
        for name, res in run_due(jobs, data_dir).items():
            if res["state"] != "wait" and not (res["state"] == "ok" and res.get("files") == 0):
                log(f"scheduler: {name} {res['state']}" + (f" ({res['error']})" if res.get("error") else ""))
        sleep(tick)
