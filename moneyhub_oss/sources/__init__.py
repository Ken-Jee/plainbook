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


class SourcesFailed(Exception):
    def __init__(self, message: str, counts: dict):
        super().__init__(message)
        self.counts = counts


def failure(name: str, error: Exception) -> str:
    return f"{name} sync failed: {str(error)[:400] or type(error).__name__}"


class Several:
    """Several sources synced one after another, as the Rust sync does."""

    def __init__(self, names: list[str]):
        self.names, self.name = names, "+".join(names)

    def sync(self, cfg) -> dict:
        counts, errors, notes = {}, [], []
        for name in self.names:
            try:
                got = get(name).sync(cfg) or {}
            except Exception as e:
                errors.append(failure(name, e))
                continue
            for k in ("added", "modified", "removed"):
                if isinstance(got.get(k), int):
                    counts[k] = counts.get(k, 0) + got[k]
            notes += [got["note"]] if got.get("note") else []
        if errors:
            raise SourcesFailed("; ".join(errors + notes), counts)
        return {**counts, "note": "; ".join(notes)} if notes else counts


def active(cfg) -> list[str]:
    """The sources to sync: the one MONEYHUB_BANK_SOURCE names, then any set up in the app."""
    from .setup import stored_kinds
    names = [cfg.bank_source] if cfg.bank_source in REGISTRY else []
    return names + [k for k in stored_kinds(cfg.bank_db) if k not in names]


def get(name: str | None) -> BankSource:
    if not name:
        raise SourceNotConfigured("no bank source configured (set MONEYHUB_BANK_SOURCE)")
    try:
        return REGISTRY[name]()
    except KeyError:
        raise SourceNotConfigured(f"unknown bank source {name!r}; choose one of {', '.join(sorted(REGISTRY))}") from None
