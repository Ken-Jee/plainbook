from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..sources import file_source, presets

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
LAYOUTS = (
    ("date", "description", "amount", "reference", "currency"),
    ("date", "description", "amount", "currency"),
    ("date", "description", "amount", "reference"),
    ("date", "description", "amount"),
)


class ParserError(Exception):
    pass


@dataclass(frozen=True)
class ParseResult:
    rows: list[dict]
    schema_version: int
    kind: str
    account: str | None = None
    institution: str | None = None
    currency: str | None = None
    balance: str | None = None
    preset: str | None = None
    observed_at: str | None = None
    nickname: str | None = None


@runtime_checkable
class Parser(Protocol):
    name: str
    version: str

    def detect(self, path: Path) -> float:
        ...

    def parse(self, path: Path) -> ParseResult:
        ...


def _head(path: Path, size: int = 8192) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read(size)
    except OSError:
        return b""


def headers(path: Path) -> list[str] | None:
    head = _head(path, 65536)
    if not head:
        return None
    first = head.splitlines()[0] if head.splitlines() else b""
    try:
        text = first.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    try:
        return next(csv.reader([text]))
    except (csv.Error, StopIteration):
        return None


def _normal(heads: list[str]) -> frozenset:
    return frozenset(h.strip().lower() for h in heads if h.strip())


def _ofx(path: Path) -> bool:
    head = _head(path).upper()
    return b"<OFX>" in head or head.startswith(b"OFXHEADER")


class CsvBankParser:
    name = "csv_bank"
    version = "1"

    def __init__(self, account: str = "", institution: str | None = None, currency: str | None = None,
                 preset: str | None = None):
        self.account = account
        self.institution = institution
        self.currency = currency
        self.preset = preset

    def detect(self, path: Path) -> float:
        path = Path(path)
        if path.suffix.lower() != ".csv":
            return 0.0
        heads = headers(path)
        if not heads:
            return 0.0
        if self.preset:
            return presets.USER_MAP_CONFIDENCE
        found = _normal(heads)
        for layout in LAYOUTS:
            if found == frozenset(layout):
                return 0.92
        if presets.detect(heads) is not None:
            return presets.PRESET_CONFIDENCE
        return 0.2

    def _mapping(self, path: Path) -> dict:
        heads = headers(path) or []
        lookup = {h.strip().lower(): h for h in heads if h.strip()}
        if frozenset(lookup) not in (frozenset(layout) for layout in LAYOUTS):
            raise ParserError("csv_bank: the CSV headers do not match a known layout")
        mapping = {"date": lookup["date"], "amount": lookup["amount"], "description": lookup["description"]}
        if "reference" in lookup:
            mapping["id"] = lookup["reference"]
        return mapping

    def _preset_choice(self, path: Path) -> tuple[dict, str | None]:
        heads = headers(path) or []
        if self.preset:
            try:
                preset = presets.get(self.preset)
            except KeyError as e:
                raise ParserError(f"csv_bank: {e}") from None
            return presets.mapping_for(preset, heads), preset.name
        canonical = tuple(frozenset(layout) for layout in LAYOUTS)
        if _normal(heads) in canonical:
            return self._mapping(path), None
        found = presets.detect(heads)
        if found is None:
            return self._mapping(path), None
        return presets.mapping_for(found, heads), found.name

    def parse(self, path: Path) -> ParseResult:
        text = file_source.decode_text(Path(path).read_bytes(), "csv")
        mapping, used = self._preset_choice(path)
        got = file_source.parse_csv(text, mapping, self.account, self.currency, self.institution)
        account = sorted(got["accounts"])[0] if got["accounts"] else self.account
        return ParseResult(rows=got["transactions"], schema_version=1, kind="transactions",
                           account=account, institution=got["institution"], currency=got["currency"],
                           balance=got.get("balance"), preset=used, nickname=got["nickname"])


class OfxParser:
    name = "ofx"
    version = "1"

    def __init__(self, account: str = "", institution: str | None = None, currency: str | None = None):
        self.account = account
        self.institution = institution
        self.currency = currency

    def detect(self, path: Path) -> float:
        path = Path(path)
        if path.suffix.lower() not in (".ofx", ".qfx") or not _ofx(path):
            return 0.0
        if path.suffix.lower() == ".qfx" or b"<INTU.BID>" in _head(path).upper():
            return 0.15
        return 0.9

    def parse(self, path: Path) -> ParseResult:
        text = file_source.decode_text(Path(path).read_bytes(), "ofx")
        got = file_source.parse_ofx(text, self.account, self.currency, self.institution)
        account = sorted(got["accounts"])[0] if got["accounts"] else self.account
        return ParseResult(rows=got["transactions"], schema_version=1, kind="transactions",
                           account=account, institution=got["institution"], currency=got["currency"],
                           balance=got.get("balance"), observed_at=got.get("observed_at"), nickname=got["nickname"])


class QfxParser(OfxParser):
    name = "qfx"

    def detect(self, path: Path) -> float:
        path = Path(path)
        if not _ofx(path):
            return 0.0
        if path.suffix.lower() == ".qfx" or b"<INTU.BID>" in _head(path).upper():
            return 0.95
        return 0.1


class ParserRegistry:
    def __init__(self):
        self._parsers: dict[str, Parser] = {}

    def register(self, parser: Parser) -> Parser:
        name = getattr(parser, "name", None)
        if not NAME_RE.fullmatch(name or ""):
            raise ValueError(f"bad parser name {name!r}")
        if not isinstance(getattr(parser, "version", None), str):
            raise ValueError(f"parser {name!r} has no version string")
        if name in self._parsers:
            raise ValueError(f"parser {name!r} is already registered")
        self._parsers[name] = parser
        return parser

    def names(self) -> list[str]:
        return sorted(self._parsers)

    def best(self, path: Path) -> Parser | None:
        found, score = None, 0.0
        for parser in self._parsers.values():
            try:
                value = float(parser.detect(Path(path)))
            except Exception:
                value = 0.0
            if 0.5 <= value <= 1.0 and value > score:
                found, score = parser, value
        return found


def registry_for(plugins=None, ocr=None, preset=None, max_bytes: int | None = None, receipt_grammar: str | None = None,
                 **options) -> ParserRegistry:
    from .bills import BillStatementParser
    from .receipt_text import ReceiptTextParser
    from .orders.amazon import AmazonParser
    from .orders.apple import AppleParser
    from .orders.ebay import EbayParser
    from .orders.walmart import WalmartParser

    registry = ParserRegistry()
    parsers = [CsvBankParser(preset=preset, **options), OfxParser(**options), QfxParser(**options),
               ReceiptTextParser(ocr_backend=ocr, grammar=receipt_grammar),
               BillStatementParser(templates=getattr(plugins, "bill_templates", None))]
    for parser in parsers:
        registry.register(parser)
    for parser in (AmazonParser(max_bytes), AppleParser(max_bytes), EbayParser(max_bytes),
                   WalmartParser(max_bytes)):
        registry.register(parser)
    for parser in (getattr(plugins, "parsers", None) or {}).values():
        try:
            registry.register(parser)
        except ValueError:
            continue
    return registry
