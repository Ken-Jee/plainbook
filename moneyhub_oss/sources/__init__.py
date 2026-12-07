from __future__ import annotations

from typing import Callable, Protocol


class SourceNotConfigured(Exception):
    pass


class BankSource(Protocol):
    name: str

    def sync(self, cfg) -> dict: ...


class DemoSource:
    name = "demo"

    def sync(self, cfg) -> dict:
        from .. import fixture
        counts = fixture.build(cfg.bank_db)
        return {"added": counts.get("transactions", 0), "modified": 0, "removed": 0}


def _plaid() -> BankSource:
    from .plaid_source import PlaidSource
    return PlaidSource()


def _simplefin() -> BankSource:
    from .simplefin import SimpleFinSource
    return SimpleFinSource()


def _file() -> BankSource:
    from .file_source import FileSource
    return FileSource()


REGISTRY: dict[str, Callable[[], BankSource]] = {
    "demo": DemoSource,
    "plaid": _plaid,
    "simplefin": _simplefin,
    "file": _file,
}


def get(name: str | None) -> BankSource:
    if not name:
        raise SourceNotConfigured("no bank source configured (set MONEYHUB_BANK_SOURCE)")
    try:
        return REGISTRY[name]()
    except KeyError:
        raise SourceNotConfigured(f"unknown bank source {name!r}; choose one of {', '.join(sorted(REGISTRY))}") from None
