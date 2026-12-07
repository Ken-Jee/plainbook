from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from ..sources import file_source
from . import ocr
from .parsers import ParseResult, ParserError

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,39}")
TEXT_SUFFIXES = frozenset({".txt"})
READ_LIMIT = 2 * 1024 * 1024
DATE = r"([0-9]{1,2}/[0-9]{1,2}/[0-9]{2,4}|[0-9]{4}-[0-9]{2}-[0-9]{2})"
MONEY = r"([0-9][0-9,]*(?:\.[0-9]{2})?)"
AMOUNT_LINE = re.compile(rf"(?i)(?:TOTAL\s+)?(?:AMOUNT|BALANCE)\s+DUE(?:\s+THIS\s+PERIOD)?\s*:?\s*\$?\s*{MONEY}")
TOTAL_DUE = re.compile(rf"(?i)\bTOTAL\s+DUE\s*:?\s*\$?\s*{MONEY}")
DUE_DATE = re.compile(rf"(?i)\bDUE\s+(?:DATE|BY)\s*[:\-]?\s*{DATE}")
PERIOD = re.compile(rf"(?i)\b(?:STATEMENT\s+|BILLING\s+)?PERIOD\s*:?\s*{DATE}\s*(?:-|to|through)\s*{DATE}")
BILLER = re.compile(r"(?i)^\s*(?:BILLER|BILL\s+FROM|FROM)\s*:\s*(.+?)\s*$")


def _cents(token: str) -> int | None:
    value = token.replace(",", "").replace("$", "").strip()
    whole, dot, frac = value.partition(".")
    if not whole.isdigit() or (dot and not frac.isdigit()):
        return None
    return int(whole) * 100 + int((frac + "00")[:2])


def _iso(token: str) -> str | None:
    try:
        if "-" in token:
            return date.fromisoformat(token).isoformat()
        month, day, year = token.split("/")
        if len(year) == 2:
            year = "20" + year
        return date(int(year), int(month), int(day)).isoformat()
    except ValueError:
        return None


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip(" \t:;,.")


class BillTemplate:
    name = "generic"
    version = "1"

    def detect(self, text: str) -> float:
        return 0.0

    def parse(self, text: str) -> dict:
        raise NotImplementedError


class GenericBillTemplate(BillTemplate):
    name = "generic"
    version = "1"

    def _amount(self, lines: list[str]) -> int | None:
        for line in lines:
            if "MINIMUM" in line.upper():
                continue
            match = AMOUNT_LINE.search(line) or TOTAL_DUE.search(line)
            if match:
                value = _cents(match.group(1))
                if value is not None:
                    return value
        return None

    def _due(self, lines: list[str]) -> str | None:
        for line in lines:
            match = DUE_DATE.search(line)
            if match:
                value = _iso(match.group(1))
                if value:
                    return value
        return None

    def _period(self, lines: list[str]) -> tuple[str | None, str | None]:
        for line in lines:
            match = PERIOD.search(line)
            if match:
                return _iso(match.group(1)), _iso(match.group(2))
        return None, None

    def _biller(self, lines: list[str]) -> str | None:
        for line in lines:
            match = BILLER.match(line)
            if match:
                value = _clean(match.group(1))
                if value:
                    return value[:120]
        for line in lines:
            value = _clean(line)
            if value:
                return value[:120]
        return None

    def detect(self, text: str) -> float:
        lines = [line for line in text.splitlines() if line.strip()]
        if self._amount(lines) is None:
            return 0.0
        return 0.82 if self._due(lines) else 0.6

    def parse(self, text: str) -> dict:
        lines = [line for line in text.splitlines() if line.strip()]
        amount = self._amount(lines)
        if amount is None:
            raise ParserError("bill_statement: no amount due was found")
        start, end = self._period(lines)
        return {"biller": self._biller(lines), "amount_due_cents": amount,
                "due_date": self._due(lines), "period_start": start, "period_end": end}


class BillTemplateRegistry:
    def __init__(self, templates=None):
        self._templates: dict[str, object] = {}
        for template in templates or ():
            try:
                self.register(template)
            except ValueError:
                continue

    def register(self, template) -> object:
        name = getattr(template, "name", None)
        if not NAME_RE.fullmatch(name or ""):
            raise ValueError(f"bad bill template name {name!r}")
        if not isinstance(getattr(template, "version", None), str):
            raise ValueError(f"bill template {name!r} has no version string")
        for method in ("detect", "parse"):
            if not callable(getattr(template, method, None)):
                raise ValueError(f"bill template {name!r} has no {method}()")
        if name in self._templates:
            raise ValueError(f"bill template {name!r} is already registered")
        self._templates[name] = template
        return template

    def names(self) -> list[str]:
        return sorted(self._templates)

    def best(self, text: str):
        found, score = None, 0.0
        for template in self._templates.values():
            try:
                value = float(template.detect(text))
            except Exception:
                value = 0.0
            if 0.5 <= value <= 1.0 and value > score:
                found, score = template, value
        return found

    def parse(self, text: str) -> dict:
        template = self.best(text)
        if template is None:
            raise ParserError("bill_statement: no bill layout matches this statement")
        return dict(template.parse(text))


class BillStatementParser:
    name = "bill_statement"
    version = "1"

    def __init__(self, templates=None, max_pages: int | None = None):
        extra = (templates.values() if isinstance(templates, dict) else templates) or ()
        self.registry = BillTemplateRegistry([GenericBillTemplate(), *extra])
        self.max_pages = max_pages

    def _text(self, path: Path) -> str:
        path = Path(path)
        suffix = path.suffix.lower()
        if suffix in TEXT_SUFFIXES:
            with open(path, "rb") as handle:
                raw = handle.read(READ_LIMIT + 1)
            return file_source.decode_text(raw[:READ_LIMIT], "txt")
        if suffix == ".pdf":
            return "\n".join(ocr.read_pdf_text(path, self.max_pages))
        raise ParserError(f"bill_statement: {suffix or 'no extension'} is not a statement file")

    def detect(self, path: Path) -> float:
        try:
            text = self._text(path)
        except (OSError, ocr.OcrError, ParserError):
            return 0.0
        if not text.strip():
            return 0.0
        template = self.registry.best(text)
        return template.detect(text) if template else 0.0

    def parse_text(self, text: str) -> dict:
        document = self.registry.parse(text)
        for key in ("biller", "amount_due_cents", "due_date", "period_start", "period_end"):
            document.setdefault(key, None)
        document["untrusted_text"] = text
        return document

    def parse(self, path: Path) -> ParseResult:
        document = self.parse_text(self._text(Path(path)))
        return ParseResult(rows=[document], schema_version=1, kind="bill")
