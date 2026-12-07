from __future__ import annotations

import contextlib
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
import io
import json
from pathlib import Path
import sys

from . import plugins
from .config import Config
from .taxonomy import Taxonomy


def _json(value):
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value)
    raise TypeError(f"plugin returned {type(value).__name__}, which is not JSON")


class _Snapshot:
    def __init__(self, data, taxonomy):
        self._data = dict(data)
        if isinstance(self._data.get("as_of"), str):
            self._data["as_of"] = date.fromisoformat(self._data["as_of"])
        self._data["tax"] = Taxonomy(taxonomy)

    def data(self):
        return self._data


def main() -> int:
    registry = plugins.Registry()
    cfg = None
    output = sys.stdout
    for line in sys.stdin:
        try:
            message = json.loads(line)
            operation = message.get("operation")
            capture, errors = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(capture), contextlib.redirect_stderr(errors):
                if operation == "init":
                    cfg = Config(**message.get("config", {}))
                    registry = plugins.load(message.get("modules"), reserved=message.get("reserved", ()))
                    result = {"describe": registry.describe(),
                              "route_permissions": registry.route_permissions,
                              "parser_meta": [{"name": p.name, "version": p.version} for p in registry.parsers.values()],
                              "bill_template_meta": [{"name": p.name, "version": p.version} for p in registry.bill_templates.values()],
                              "command_help": {name: text for name, (_, text) in registry.commands.items()}}
                elif operation == "describe":
                    result = registry.describe()
                elif operation == "route":
                    handler = registry.routes[message["name"]]
                    snapshot = _Snapshot(message["data"], message["taxonomy"])
                    found = handler(plugins.View(snapshot), dict(message.get("query") or {}))
                    result = found if isinstance(found, dict) else {"result": found}
                elif operation == "command":
                    handler, _ = registry.commands[message["name"]]
                    code = int(handler(list(message.get("args") or []), cfg) or 0)
                    result = {"code": code}
                elif operation in ("parser_detect", "parser_parse", "bill_detect", "bill_parse"):
                    bank = registry.bill_templates if operation.startswith("bill_") else registry.parsers
                    handler = bank[message["name"]]
                    if operation.endswith("detect"):
                        score = float(handler.detect(message["text"] if operation.startswith("bill_") else Path(message["path"])))
                        result = score if 0.0 <= score <= 1.0 else 0.0
                    else:
                        result = handler.parse(message["text"] if operation.startswith("bill_") else Path(message["path"]))
                else:
                    raise ValueError("unknown plugin host operation")
            if operation == "command":
                result.update(stdout=capture.getvalue(), stderr=errors.getvalue())
            response = {"ok": result}
            encoded = json.dumps(response, default=_json, ensure_ascii=True, separators=(",", ":"))
        except (Exception, SystemExit) as error:
            encoded = json.dumps({"error": {"class": type(error).__name__, "message": str(error)[:200]}},
                                 ensure_ascii=True, separators=(",", ":"))
        output.write(encoded + "\n")
        output.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
