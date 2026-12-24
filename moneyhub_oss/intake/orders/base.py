from __future__ import annotations

import csv
import io
import re
import unicodedata
from datetime import date
from decimal import Decimal
from pathlib import Path

from ...sizes import size_text
from ..catalog import Limits
from ..parsers import ParseResult, ParserError, headers

MAX_ROWS = 50_000
MAX_CENTS = 9_223_372_036_854_775_807
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
CURRENCY_RE = re.compile(r"[A-Z]{3}")
MONEY_RE = re.compile(r"^-?\d+(\.\d{1,2})?$")

ORDER_ID, ORDER_DATE, MERCHANT, TITLE, QTY, UNIT, ITEM_TOTAL, TOTAL, TAX, SHIPPING, CURRENCY = range(11)
WIDTH = 11


def _text(path: Path, max_bytes: int) -> str:
    path = Path(path)
    try:
        size = path.stat().st_size
    except (OSError, ValueError) as e:
        raise ParserError(f"orders: cannot read the file: {getattr(e, 'strerror', None) or e}") from e
    if size > max_bytes:
        raise ParserError(f"orders: the file is larger than the intake limit of {size_text(max_bytes)}")
    try:
        data = path.read_bytes()
    except (OSError, ValueError) as e:
        raise ParserError(f"orders: cannot read the file: {getattr(e, 'strerror', None) or e}") from e
    if len(data) > max_bytes:
        raise ParserError(f"orders: the file is larger than the intake limit of {size_text(max_bytes)}")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise ParserError("orders: the file is not UTF-8 text") from e


def _records(text: str, layout: tuple[str, ...]) -> list[tuple[int, tuple[str, ...]]]:
    reader = csv.reader(io.StringIO(text), strict=True)
    try:
        head = next(reader)
    except StopIteration:
        raise ParserError("orders: the file is empty") from None
    except csv.Error as e:
        raise ParserError(f"orders: bad CSV: {e}") from e
    if tuple(head) != tuple(layout):
        raise ParserError("orders: the CSV headers do not match the layout")
    got: list[tuple[int, tuple[str, ...]]] = []
    try:
        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue
            number = reader.line_num
            if len(row) != WIDTH:
                raise ParserError(f"orders: row {number} has {len(row)} columns; expected {WIDTH}")
            if len(got) >= MAX_ROWS:
                raise ParserError(f"orders: more than {MAX_ROWS} rows")
            got.append((number, tuple(row)))
    except csv.Error as e:
        raise ParserError(f"orders: bad CSV near row {reader.line_num}: {e}") from e
    return got


def _value(raw: str, field: str, line: int) -> str:
    text = (raw or "").strip()
    if not text:
        raise ParserError(f"orders: line {line}: {field} is empty")
    return text


def _money(raw: str, field: str, line: int) -> int:
    text = (raw or "").strip().replace(",", "").replace("$", "")
    if not text:
        raise ParserError(f"orders: line {line}: {field} is empty")
    if not MONEY_RE.fullmatch(text):
        raise ParserError(f"orders: line {line}: {field} is not a plain amount")
    value = Decimal(text)
    if not value.is_zero() and value.adjusted() > 16:
        raise ParserError(f"orders: line {line}: {field} is too large")
    cents = int(value * 100)
    if abs(cents) > MAX_CENTS:
        raise ParserError(f"orders: line {line}: {field} is too large")
    return cents


def _quantity(raw: str, line: int) -> int:
    text = (raw or "").strip()
    if not text.isascii() or not text.isdigit():
        raise ParserError(f"orders: line {line}: quantity is not a whole number")
    if len(text) > 7:
        raise ParserError(f"orders: line {line}: quantity is out of range")
    value = int(text)
    if value < 1 or value > 1_000_000:
        raise ParserError(f"orders: line {line}: quantity is out of range")
    return value


def _when(raw: str, line: int) -> str:
    text = (raw or "").strip()
    if not DATE_RE.fullmatch(text):
        raise ParserError(f"orders: line {line}: date is not YYYY-MM-DD")
    try:
        date.fromisoformat(text)
    except ValueError as e:
        raise ParserError(f"orders: line {line}: date is not a real date") from e
    return text


def _currency(raw: str, line: int) -> str:
    text = (raw or "").strip().upper()
    if not CURRENCY_RE.fullmatch(text):
        raise ParserError(f"orders: line {line}: currency is not a three-letter code")
    return text


def _orders(records: list[tuple[int, tuple[str, ...]]], source: str) -> list[dict]:
    orders: dict[str, dict] = {}
    for line, row in records:
        order_id = _value(row[ORDER_ID], "order id", line)
        when = _when(row[ORDER_DATE], line)
        merchant = _value(row[MERCHANT], "merchant", line)
        title = _value(row[TITLE], "item title", line)
        if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in title):
            raise ParserError(f"orders: line {line}: item title has control characters")
        quantity = _quantity(row[QTY], line)
        unit_cents = _money(row[UNIT], "unit price", line)
        item_cents = _money(row[ITEM_TOTAL], "item total", line)
        total_cents = _money(row[TOTAL], "order total", line)
        if total_cents <= 0:
            raise ParserError(f"orders: line {line}: the order total must be greater than zero")
        tax_cents = _money(row[TAX], "tax", line)
        shipping_cents = _money(row[SHIPPING], "shipping", line)
        currency = _currency(row[CURRENCY], line)
        found = orders.get(order_id)
        if found is None:
            found = {"source": source, "order_id": order_id, "date": when, "merchant": merchant,
                     "items": [], "total_cents": total_cents, "tax_cents": tax_cents,
                     "shipping_cents": shipping_cents, "currency": currency}
            orders[order_id] = found
        elif (found["date"], found["merchant"], found["total_cents"], found["tax_cents"],
              found["shipping_cents"], found["currency"]) != (when, merchant, total_cents, tax_cents,
                                                              shipping_cents, currency):
            raise ParserError(f"orders: order {order_id}: rows disagree on the order totals")
        found["items"].append({"title": title, "qty": quantity, "unit_cents": unit_cents,
                               "total_cents": item_cents})
    return list(orders.values())


def detect_layout(path: Path, layout: tuple[str, ...]) -> float:
    path = Path(path)
    try:
        head = headers(path)
    except Exception:
        return 0.0
    if head is None:
        return 0.0
    return 0.9 if tuple(head) == tuple(layout) else 0.0


def parse_orders(path: Path, layout: tuple[str, ...], source: str, max_bytes: int) -> ParseResult:
    text = _text(Path(path), max_bytes)
    rows = _orders(_records(text, layout), source)
    return ParseResult(rows=rows, schema_version=1, kind="order")


class OrderParser:
    name = ""
    version = "1"
    source = ""
    layout: tuple[str, ...] = ()
    synthetic = True

    def __init__(self, max_bytes: int | None = None):
        self.max_bytes = Limits().max_bytes if max_bytes is None else max(0, int(max_bytes))

    def detect(self, path: Path) -> float:
        return detect_layout(path, self.layout)

    def parse(self, path: Path) -> ParseResult:
        return parse_orders(Path(path), self.layout, self.source, self.max_bytes)
